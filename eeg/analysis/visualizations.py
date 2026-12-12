"""Frozen, descriptive publication-visualization calculations.

This module owns scientific calculation.  Report code may only read the
persisted arrays and descriptors produced here.
"""

from __future__ import annotations

from collections import defaultdict

import numpy as np

from eeg.run_count import run_count_of

from .components import build_path_screened_control_registry
from .processing import filter_continuous, slice_retained_epoch
from .scientific_policy import CONDITIONS, ELECTRODES, STREAMS
from .sd_epoch_floor import sd_epoch_floor


# v5 (B follow-on) the SD Morlet figure leaves out the
# not-evaluable SD epoch and saves the epoch/Run counts behind each panel.
VISUALIZATION_POLICY_ID = "experiment1_publication_visualizations_full_10s.v5"
MORLET_SD_EPOCH_RULE = "d96_not_evaluable_sd_epoch_left_out_of_the_sd_morlet_figure"
DISPLAY_STREAMS = ("wireless", "sd")
DISPLAY_CHANNELS = ELECTRODES
TOPO_DISPLAY_CHANNELS = tuple(
    "T7" if name == "T3" else "T8" if name == "T4" else name
    for name in DISPLAY_CHANNELS
)
TOPO_RESOLUTION = 64
MORLET_FREQUENCIES = {
    "wireless": np.arange(5.0, 61.0, 1.0, dtype="<f8"),
    "sd": np.arange(5.0, 121.0, 1.0, dtype="<f8"),
}
MORLET_DECIMATION = {"wireless": 10, "sd": 20}
SAMPLE_RATES = {"wireless": 125, "sd": 250}
THEORETICAL_PHASE_DEGREES = 72.0
SPATIAL_ALIAS_COMPONENT_ID = "condition_90_h1"
TOPO_COLOR_DOMAINS_DB = {
    "alias_35_hz": (-40.0, 40.0),
    "mains_50_hz": (-40.0, 40.0),
}
MORLET_COLOR_DOMAIN_DB = (-80.0, 80.0)


def policy_snapshot() -> dict:
    return {
        "policy_id": VISUALIZATION_POLICY_ID,
        "status": "fixed_descriptive_non_inferential",
        "aggregation": "linear_within_run_then_equal_weight_across_24_runs_then_db",
        "topomap": {
            "montage": "MNE standard_1020",
            "display_aliases": {"T3": "T7", "T4": "T8"},
            "interpolation": "MNE CloughTocher2DInterpolator cubic",
            "resolution": TOPO_RESOLUTION,
            "extrapolate": "head",
            "border": "mean",
            "color_domains_db": "pooled_finite_q02_q98_per_stream_across_all_active_component_maps",
        },
        "phase": {
            "frequency_hz": 50.0,
            "pipeline": "raw",
            "pipeline_note": "D-79: raw form (no notch); the no-notch variant was deleted",
            "mean_removal": True,
            "window": "numpy_hanning",
            "projection_sign": "negative_complex_exponential",
            "epoch_reference": "circular_mean_channels_1_through_8",
            "run_aggregation": "circular_equal_epoch_weight",
            "experiment_aggregation": "circular_equal_run_weight",
            "theoretical_4ms_reference_degrees": THEORETICAL_PHASE_DEGREES,
            "retained_interval_s": 10,
            "continuous_filtering": True,
        },
        "morlet": {
            "implementation": "mne.time_frequency.tfr_array_morlet",
            "frequencies_hz": {key: value.tolist() for key, value in MORLET_FREQUENCIES.items()},
            "n_cycles": "maximum_of_3_and_0.25_times_frequency_hz",
            "output": "power",
            "decimation": MORLET_DECIMATION,
            "average_order": "single_epoch_power_then_channels_then_occurrence_within_run_then_runs",
            # B follow-on: an SD epoch calls
            # "not evaluable" is left out of both SD panels; the live stream keeps all 24.
            "sd_epoch_rule": MORLET_SD_EPOCH_RULE,
            "counts_saved": "averaged_epoch_count_averaged_run_count_occurrence_run_count",
            "separator_columns": 1,
            "baseline": None,
            "color_domain_db": "pooled_finite_q02_q98_per_stream_across_averaged_and_stitched",
            "retained_interval_s": 10,
            "time_coordinate_s": [-5.0, 5.0],
            "continuous_filtering": True,
        },
    }


def _db(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype="<f8")
    result = np.full(values.shape, np.nan, dtype="<f8")
    valid = np.isfinite(values) & (values > 0.0)
    result[valid] = 10.0 * np.log10(values[valid])
    return result


def welch_overlay(inputs: dict) -> dict:
    """Aggregate existing approved Welch outputs without recomputing PSD."""

    linear = np.asarray(inputs["run_psd_linear_uv2_per_hz"], dtype="<f8")
    # Scientific input order is SD, Wireless; presentation order is Wireless, SD.
    display_linear = np.stack((linear[:, 1], linear[:, 0]), axis=1)
    mean_linear = np.mean(display_linear, axis=(0, 3))
    registry = inputs["component_registry"]
    markers = {}
    for condition in CONDITIONS:
        rows = []
        for component in registry["components"]:
            if int(component["active_condition_hz"]) != condition:
                continue
            rows.append({
                "component_id": component["component_id"],
                "harmonic": int(component["harmonic"]),
                "physical_frequency_hz": float(component["physical_frequency_hz"]),
                "wireless_alias_hz": float(component["aliases_hz"]["wireless"]),
                "sd_coordinate_hz": float(component["aliases_hz"]["sd"]),
                "control_conditions_hz": list(component["final_control_conditions_hz"]),
            })
        markers[str(condition)] = rows
    return {
        "frequency_hz": np.asarray(inputs["frequency_hz"], dtype="<f8"),
        "power_db": _db(mean_linear),
        "stream_order": list(DISPLAY_STREAMS),
        "condition_order_hz": list(CONDITIONS),
        "markers_by_condition": markers,
        "mains_frequency_hz": 50.0,
        "units": "dB uV^2/Hz",
    }


def _topomap_geometry() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    import mne
    from mne.channels.layout import _find_topomap_coords
    from mne.viz.topomap import _make_head_outlines, _setup_interp

    info = mne.create_info(list(TOPO_DISPLAY_CHANNELS), 125.0, "eeg")
    info.set_montage(mne.channels.make_standard_montage("standard_1020"))
    sphere = np.array([0.0, 0.0, 0.0, 0.095], dtype=float)
    positions = _find_topomap_coords(
        info, picks=np.arange(16), sphere=tuple(sphere)
    )
    outlines = _make_head_outlines(sphere, positions, "head", (0.0, 0.0))
    extent, xi, yi, _ = _setup_interp(
        positions, TOPO_RESOLUTION, "cubic", "head", outlines, "mean"
    )
    radius = float(outlines["clip_radius"][0])
    origin = outlines["clip_origin"]
    mask = (
        ((xi - float(origin[0])) / radius) ** 2
        + ((yi - float(origin[1])) / radius) ** 2
        <= 1.0
    )
    return positions.astype("<f8"), np.asarray(extent, dtype="<f8"), mask, np.stack((xi, yi))


def topomap_sensor_coordinates() -> np.ndarray:
    """Return the frozen two-dimensional display coordinates for all 16 sensors."""

    positions, _, _, _ = _topomap_geometry()
    return positions.copy()


def _interpolate_topomaps(channel_values: np.ndarray) -> dict:
    from mne.viz.topomap import _make_head_outlines, _setup_interp

    positions, extent, mask, coordinates = _topomap_geometry()
    sphere = np.array([0.0, 0.0, 0.0, 0.095], dtype=float)
    outlines = _make_head_outlines(sphere, positions, "head", (0.0, 0.0))
    _, xi, yi, interpolator = _setup_interp(
        positions, TOPO_RESOLUTION, "cubic", "head", outlines, "mean"
    )
    grids = []
    for values in np.asarray(channel_values):
        grid = np.asarray(
            interpolator.set_values(values).set_locations(xi, yi)(),
            dtype="<f8",
        )
        grid[~mask] = np.nan
        grids.append(grid)
    return {
        "grid": np.stack(grids),
        "extent": extent,
        "mask": mask.astype("u1"),
        "grid_coordinates": coordinates.astype("<f8"),
        "sensor_coordinates": positions,
    }


def spatial_topographies(inputs: dict) -> dict:
    registry = sorted(
        inputs["component_registry"]["components"],
        key=lambda row: (int(row["harmonic"]), int(row["active_condition_hz"])),
    )
    component_maps = []
    map_order = []
    for row in registry:
        condition_index = CONDITIONS.index(int(row["active_condition_hz"]))
        component = np.asarray(
            inputs["run_component_channels_linear"][row["component_id"]],
            dtype="<f8",
        )
        active_values = _db(np.mean(component[:, :, condition_index, :], axis=0))
        for stream_index, stream in ((1, "wireless"), (0, "sd")):
            component_maps.append(active_values[stream_index])
            map_order.append({
                "kind": "active_target_power",
                "component_id": row["component_id"],
                "harmonic": int(row["harmonic"]),
                "active_condition_hz": int(row["active_condition_hz"]),
                "stream": stream,
                "target_frequency_hz": float(row["aliases_hz"][stream]),
            })

    # the mains context is read from the raw form (unnotched).
    raw_form_psd = np.asarray(inputs["run_psd_linear_uv2_per_hz"], dtype="<f8")
    frequency = np.asarray(inputs["frequency_hz"], dtype="<f8")
    fifty_index = int(np.flatnonzero(np.isclose(frequency, 50.0))[0])
    mains_values = _db(np.mean(raw_form_psd[..., fifty_index], axis=(0, 2)))
    values = np.stack(component_maps + [mains_values[1], mains_values[0]])
    map_order.extend([
        {"kind": "mains_context", "stream": "wireless", "target_frequency_hz": 50.0},
        {"kind": "mains_context", "stream": "sd", "target_frequency_hz": 50.0},
    ])
    interpolation = _interpolate_topomaps(values)
    wireless = np.concatenate([values[index].ravel() for index, row in enumerate(map_order) if row["kind"] == "active_target_power" and row["stream"] == "wireless"])
    sd = np.concatenate([values[index].ravel() for index, row in enumerate(map_order) if row["kind"] == "active_target_power" and row["stream"] == "sd"])
    domains = {
        "wireless_components": np.quantile(wireless[np.isfinite(wireless)], [0.02, 0.98]).tolist(),
        "sd_components": np.quantile(sd[np.isfinite(sd)], [0.02, 0.98]).tolist(),
        "mains_50_hz": np.quantile(values[-2:][np.isfinite(values[-2:])], [0.02, 0.98]).tolist(),
    }
    return {
        **interpolation,
        **_effect_maps(inputs, registry),
        "channel_values_db": values,
        "map_order": map_order,
        "channel_order": list(DISPLAY_CHANNELS),
        "display_coordinate_names": list(TOPO_DISPLAY_CHANNELS),
        "color_domains_db": domains,
        "component_registry_reference": "all_H1_H2_H3_components",
        "units": "dB uV^2",
    }


def _effect_maps(inputs: dict, registry_rows: list[dict]) -> dict:
    """Per-channel effect: refresh on minus the recording's own controls.

    Per run and channel: dB(power at the target position, headset at the
    component's rate) minus the mean of dB(power at the same position with the
    headset at each of THIS recording's collision-safe control rates), then the
    equal-weight mean over the N planned runs. Same estimator form as the primary
    run-level contrast, resolved per channel. A component with no
    collision-safe control on a recording is NaN and marked not_evaluable.
    """

    screened = inputs.get("path_screened_control_registry") or build_path_screened_control_registry()
    by_id = {row["component_id"]: row for row in screened["components"]}
    values, order = [], []
    for row in registry_rows:
        component = np.asarray(
            inputs["run_component_channels_linear"][row["component_id"]],
            dtype="<f8",
        )
        active_index = CONDITIONS.index(int(row["active_condition_hz"]))
        for stream_index, stream in ((1, "wireless"), (0, "sd")):
            controls = list(
                by_id[row["component_id"]]["by_recording"][stream]["control_conditions_hz"]
            )
            if controls:
                control_db = np.mean(
                    [_db(component[:, stream_index, CONDITIONS.index(int(c))]) for c in controls],
                    axis=0,
                )
                per_run = _db(component[:, stream_index, active_index]) - control_db
                channel_values = np.mean(per_run, axis=0)
            else:
                channel_values = np.full(len(DISPLAY_CHANNELS), np.nan, dtype="<f8")
            values.append(channel_values)
            order.append({
                "kind": "effect_refresh_minus_control",
                "component_id": row["component_id"],
                "harmonic": int(row["harmonic"]),
                "active_condition_hz": int(row["active_condition_hz"]),
                "stream": stream,
                "target_frequency_hz": float(row["aliases_hz"][stream]),
                "control_conditions_hz": [int(c) for c in controls],
                "status": "evaluable" if controls else "not_evaluable",
            })
    values = np.stack(values)
    evaluable = [i for i, meta in enumerate(order) if meta["status"] == "evaluable"]
    if evaluable:
        interpolated = _interpolate_topomaps(values[evaluable])
        grid = np.full((len(order),) + interpolated["grid"].shape[1:], np.nan, dtype="<f8")
        grid[evaluable] = interpolated["grid"]
    else:
        grid = np.full((len(order), TOPO_RESOLUTION, TOPO_RESOLUTION), np.nan, dtype="<f8")
    finite = np.abs(values[np.isfinite(values)])
    bound = float(np.quantile(finite, 0.98)) if finite.size else 1.0
    bound = bound if bound > 0.0 else 1.0
    domains = {}
    for stream in ("wireless", "sd"):
        picked = [values[i] for i, m in enumerate(order) if m["stream"] == stream and m["status"] == "evaluable"]
        if picked:
            stack = np.abs(np.concatenate(picked)[np.isfinite(np.concatenate(picked))])
            top = float(np.quantile(stack, 0.98)) if stack.size else 0.0
        else:
            top = 0.0
        domains[stream] = [-(top or 1.0), top or 1.0]
    return {
        "effect_channel_values_db": values,
        "effect_grid": grid,
        "effect_map_order": order,
        "effect_color_domain_db": [-bound, bound],
        "effect_color_domains_by_stream_db": domains,
        "effect_units": "dB (refresh on minus mean of the recording's own collision-safe controls)",
    }


def run_distributions(inputs: dict) -> dict:
    run_count = run_count_of(inputs)
    series, medians = [], []
    for component in inputs["component_registry"]["components"]:
        if component["testability_status"] != "uniquely_testable":
            continue
        component_id = component["component_id"]
        values = inputs["run_differences_db"][component_id]
        if values is None:
            continue
        for stream_index, stream in enumerate(STREAMS):
            current = np.asarray(values[:, stream_index], dtype="<f8")
            if current.shape != (run_count,):
                raise ValueError(f"Run distributions require {run_count} Run values (got {current.shape})")
            series.append({
                "component_id": component_id,
                "stream": stream,
                "active_condition_hz": int(component["active_condition_hz"]),
                "harmonic": int(component["harmonic"]),
                "wireless_alias_hz": float(component["aliases_hz"]["wireless"]),
                "values_db": current,
                "jitter": np.linspace(-0.14, 0.14, run_count, dtype="<f8"),
            })
            medians.append(float(np.median(current)))
    return {"series": series, "medians_db": medians, "n_runs": run_count, "units": "dB active minus equal-weight control"}


def run_condition_frequency_heatmaps(inputs: dict) -> dict:
    """Project existing Run-condition Welch spectra without recomputing PSD."""

    run_count = run_count_of(inputs)
    linear = np.asarray(inputs["run_psd_linear_uv2_per_hz"], dtype="<f8")
    if linear.shape[0] != run_count:
        raise ValueError(f"Run-condition heatmaps require {run_count} Runs (got {linear.shape[0]})")
    power_db = _db(np.mean(linear, axis=3))
    frequency = np.asarray(inputs["frequency_hz"], dtype="<f8")
    domains = {}
    for stream_index, stream in enumerate(STREAMS):
        valid_frequency = frequency <= (125.0 if stream == "sd" else 62.5)
        values = power_db[:, stream_index, :, :][..., valid_frequency]
        domains[stream] = np.quantile(values[np.isfinite(values)], [0.02, 0.98]).tolist()
    return {
        "frequency_hz": frequency,
        "power_db": power_db,
        "stream_order": list(STREAMS),
        "condition_order_hz": list(CONDITIONS),
        "run_count": run_count,
        "color_domains_db": domains,
        "units": "dB uV^2/Hz",
    }


def complex_phase_projection(epoch: np.ndarray, sample_rate_hz: float) -> np.ndarray:
    """Return fixed 50-Hz complex coefficients, one per channel."""

    values = np.asarray(epoch, dtype="<f8")
    if values.ndim != 2 or values.shape[0] != 16:
        raise ValueError("phase projection requires channels by samples")
    centered = values - np.mean(values, axis=1, keepdims=True)
    window = np.hanning(values.shape[1])
    time = np.arange(values.shape[1], dtype="<f8") / float(sample_rate_hz)
    carrier = np.exp(-2j * np.pi * 50.0 * time)
    return np.sum(centered * window * carrier, axis=1) / np.sum(window)


def _unit(values: np.ndarray) -> np.ndarray:
    magnitude = np.abs(values)
    result = np.zeros(values.shape, dtype="<c16")
    valid = np.isfinite(magnitude) & (magnitude > np.finfo(float).eps)
    result[valid] = values[valid] / magnitude[valid]
    return result


def _continuous_processed_span(verified: dict, stream: str, pipeline: str) -> np.ndarray:
    value_key = "live_values_uv" if stream == "wireless" else "sd_values_uv"
    map_key = "live_source_map" if stream == "wireless" else "sd_source_map"
    values = np.ascontiguousarray(np.asarray(verified["arrays"][value_key]).T, dtype="<f8")
    source_indices = np.asarray(
        verified["arrays"][map_key]["persisted_row_index"], dtype=np.int64
    )
    return filter_continuous(
        values, SAMPLE_RATES[stream], pipeline, source_indices=source_indices
    )


def phase_diagnostic(raw_runs: list[dict]) -> dict:
    run_phase, run_magnitude = [], []
    for verified in raw_runs:
        epochs = sorted(verified["epochs"], key=lambda row: int(row["sequence_index"]))
        processed_span = _continuous_processed_span(
            verified, "wireless", "raw"
        )
        epoch_relative, epoch_magnitude = [], []
        for row in epochs:
            start, end = (int(value) for value in row["live"]["offsets"][:2])
            processed = slice_retained_epoch(processed_span, 125, start, end)
            coefficient = complex_phase_projection(processed, 125.0)
            cyton_reference = np.mean(_unit(coefficient[:8]))
            if abs(cyton_reference) <= np.finfo(float).eps:
                continue
            epoch_relative.append(_unit(coefficient) / _unit(np.asarray([cyton_reference]))[0])
            epoch_magnitude.append(np.abs(coefficient))
        available = len(epoch_relative)
        if not available:
            run_phase.append(np.full(16, np.nan + 1j * np.nan))
            run_magnitude.append(np.full(16, np.nan))
        else:
            run_phase.append(np.mean(np.stack(epoch_relative), axis=0))
            run_magnitude.append(np.mean(np.stack(epoch_magnitude), axis=0))
    run_phase_array = np.stack(run_phase)
    run_unit = _unit(run_phase_array)
    valid_phase = (
        np.isfinite(run_phase_array.real)
        & np.isfinite(run_phase_array.imag)
        & (np.abs(run_phase_array) > np.finfo(float).eps)
    )
    valid_run_count = np.sum(valid_phase, axis=0)
    phase = np.full(16, np.nan + 1j * np.nan, dtype="<c16")
    has_phase = valid_run_count > 0
    phase[has_phase] = np.sum(
        np.where(valid_phase, run_unit, 0.0), axis=0
    )[has_phase] / valid_run_count[has_phase]
    run_magnitude_array = np.stack(run_magnitude)
    valid_magnitude = np.isfinite(run_magnitude_array)
    magnitude_count = np.sum(valid_magnitude, axis=0)
    magnitude = np.full(16, np.nan, dtype="<f8")
    has_magnitude = magnitude_count > 0
    magnitude[has_magnitude] = np.sum(
        np.where(valid_magnitude, run_magnitude_array, 0.0), axis=0
    )[has_magnitude] / magnitude_count[has_magnitude]
    maximum_magnitude = float(np.nanmax(magnitude))
    magnitude_relative = (
        magnitude / maximum_magnitude
        if maximum_magnitude > 0.0
        else np.zeros(16, dtype="<f8")
    )
    availability = has_phase & has_magnitude
    return {
        "relative_phase_radians": np.angle(phase),
        "relative_phase_degrees": np.degrees(np.angle(phase)),
        "magnitude_uv": magnitude,
        "display_magnitude_relative": magnitude_relative,
        "availability": availability.astype("u1"),
        "run_count": valid_run_count.astype("<i2"),
        "channel_order": [f"CH{index}" for index in range(1, 17)],
        "group": ["Cyton"] * 8 + ["Daisy"] * 8,
        "theoretical_4ms_reference_degrees": THEORETICAL_PHASE_DEGREES,
    }


def _morlet_epoch_power(epoch: np.ndarray, stream: str) -> np.ndarray:
    from mne.time_frequency import tfr_array_morlet

    frequencies = MORLET_FREQUENCIES[stream]
    power = tfr_array_morlet(
        np.asarray(epoch, dtype="<f8")[None, :, :],
        sfreq=float(SAMPLE_RATES[stream]),
        freqs=frequencies,
        n_cycles=np.maximum(3.0, 0.25 * frequencies),
        output="power",
        decim=MORLET_DECIMATION[stream],
        n_jobs=1,
        zero_mean=True,
        verbose=False,
    )[0]
    return np.mean(power, axis=0)


def morlet_sd_left_out_indices(verified: dict) -> set[int]:
    """The SD epochs of one Run the SD Morlet panels leave out (B follow-on).

    The list is the count itself (``sd_epoch_floor``), the same one the SD cell
    and the SD Run spectrum (``aggregate_run_spectra``) use, on the same
    ``sequence_index`` coordinates. An epoch with no ``sd_evaluability`` fails closed.
    """

    floor = sd_epoch_floor(list(verified["epochs"]))
    return {int(value) for value in floor["sd_not_evaluable_sequence_indices"]}


def morlet_power(raw_runs: list[dict]) -> dict:
    """Incrementally accumulate single-epoch Morlet power.

    B follow-on: on SD an epoch calls "not evaluable" is skipped, so the
    Run average of that condition holds 23 epochs and that occurrence slot averages
    the Runs that have it. The live stream always uses all 24. The epoch and Run
    counts behind every panel and slot are saved with the figure.
    """

    run_averages = defaultdict(list)
    epoch_totals = defaultdict(int)
    occurrence_sums = {}
    occurrence_counts = defaultdict(int)
    times = {}
    left_out = []
    for run_index, verified in enumerate(raw_runs):
        epochs = sorted(verified["epochs"], key=lambda row: int(row["sequence_index"]))
        sd_left_out = morlet_sd_left_out_indices(verified)
        processed_spans = {
            stream: _continuous_processed_span(
                verified, stream, "highpass_notch"
            )
            for stream in DISPLAY_STREAMS
        }
        seen = defaultdict(int)
        local = defaultdict(list)
        for row in epochs:
            condition = int(row["condition_hz"])
            occurrence = seen[condition]
            seen[condition] += 1
            sequence_index = int(row["sequence_index"])
            for stream, field in (
                ("wireless", "live"),
                ("sd", "sd"),
            ):
                if stream == "sd" and sequence_index in sd_left_out:
                    left_out.append({
                        "run_position": run_index,
                        "sequence_index": sequence_index,
                        "condition_hz": condition,
                        "occurrence": occurrence,
                    })
                    continue
                start, end = (int(value) for value in row[field]["offsets"][:2])
                processed = slice_retained_epoch(
                    processed_spans[stream], SAMPLE_RATES[stream], start, end
                )
                power = _morlet_epoch_power(processed, stream)
                key = (stream, condition, occurrence)
                occurrence_sums[key] = occurrence_sums.get(key, 0.0) + power
                occurrence_counts[key] += 1
                local[(stream, condition)].append(power)
                if stream not in times:
                    times[stream] = (
                        np.arange(power.shape[1], dtype="<f8")
                        * MORLET_DECIMATION[stream] / SAMPLE_RATES[stream]
                        - 5.0
                    )
        for key, values in local.items():
            run_averages[key].append(np.mean(np.stack(values), axis=0))
            epoch_totals[key] += len(values)
    averaged, stitched = {}, {}
    averaged_epoch_count, averaged_run_count, occurrence_run_count = {}, {}, {}
    for stream in DISPLAY_STREAMS:
        empty = np.full(
            (len(MORLET_FREQUENCIES[stream]), len(times[stream])), np.nan
        )
        averaged[stream] = np.stack([
            _db(np.mean(np.stack(run_averages[(stream, condition)]), axis=0))
            if run_averages[(stream, condition)] else empty
            for condition in CONDITIONS
        ])
        averaged_epoch_count[stream] = [
            int(epoch_totals[(stream, condition)]) for condition in CONDITIONS
        ]
        averaged_run_count[stream] = [
            len(run_averages[(stream, condition)]) for condition in CONDITIONS
        ]
        occurrence_run_count[stream] = [
            [int(occurrence_counts[(stream, condition, occurrence)]) for occurrence in range(24)]
            for condition in CONDITIONS
        ]
        blocks = []
        for condition in CONDITIONS:
            condition_blocks = []
            for occurrence in range(24):
                key = (stream, condition, occurrence)
                # The mean over the Runs that have this occurrence (23 when one Run's
                # SD epoch was left out); a slot no Run has stays blank.
                condition_blocks.append(
                    occurrence_sums[key] / occurrence_counts[key]
                    if occurrence_counts[key] else empty
                )
                if occurrence < 23:
                    condition_blocks.append(
                        np.full((len(MORLET_FREQUENCIES[stream]), 1), np.nan)
                    )
            blocks.append(_db(np.concatenate(condition_blocks, axis=1)))
        stitched[stream] = np.stack(blocks)
    color_domains = {}
    for stream in DISPLAY_STREAMS:
        pooled = np.concatenate((averaged[stream].ravel(), stitched[stream].ravel()))
        finite = pooled[np.isfinite(pooled)]
        color_domains[stream] = np.quantile(finite, [0.02, 0.98]).tolist()
    return {
        "frequency_hz": MORLET_FREQUENCIES,
        "time_seconds": times,
        "averaged_power_db": averaged,
        "stitched_power_db": stitched,
        "condition_order_hz": list(CONDITIONS),
        "units": "dB uV^2",
        "baseline": None,
        "occurrences_per_condition": 24,
        "separator_columns": 23,
        "color_domain_db": color_domains,
        # B follow-on: the counts behind each panel, saved so the report shows
        # them instead of assuming 24 epochs or 24 Runs.
        "averaged_epoch_count": averaged_epoch_count,
        "averaged_run_count": averaged_run_count,
        "occurrence_run_count": occurrence_run_count,
        "sd_not_evaluable_left_out": {
            "decision": "D-96: B (Morlet follow-on)",
            "rule": MORLET_SD_EPOCH_RULE,
            "stream": "sd",
            "live_stream_affected": False,
            "epochs": left_out,
        },
    }


def build_publication_visualizations(inputs: dict) -> dict:
    raw_runs = inputs.get("visualization_runs")
    # The phase and Morlet figures are built from the N verified raw Runs; they
    # are left out only when the caller explicitly passes none (None), never
    # silently because the count differs.
    if raw_runs is not None:
        run_count = run_count_of(inputs)
        if not isinstance(raw_runs, list) or len(raw_runs) != run_count:
            raise ValueError(
                f"visualization_runs must list the {run_count} planned Runs or be None"
            )
    result = {
        "policy": policy_snapshot(),
        "welch_psd_overlay": welch_overlay(inputs),
        "spatial_topographies": spatial_topographies(inputs),
        "run_distributions": run_distributions(inputs),
        "run_condition_frequency_heatmaps": run_condition_frequency_heatmaps(inputs),
    }
    if raw_runs is not None:
        result.update({
            "cyton_daisy_phase": phase_diagnostic(raw_runs),
            "morlet_power": morlet_power(raw_runs),
        })
    return result


__all__ = [
    "VISUALIZATION_POLICY_ID", "build_publication_visualizations",
    "complex_phase_projection", "morlet_power", "morlet_sd_left_out_indices", "phase_diagnostic",
    "policy_snapshot", "run_condition_frequency_heatmaps", "run_distributions", "spatial_topographies",
    "welch_overlay",
]
