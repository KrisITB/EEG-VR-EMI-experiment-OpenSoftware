"""Deterministic Matplotlib rendering from saved publication figure data only."""

from __future__ import annotations

import base64
from html import escape
from io import BytesIO
import io
import json
import re

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image

from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN

from . import polish
from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
# The Run-axis ticks of the mains figure (1, 6, 12, 18, 24 at 24 Runs), reused for the Run-by-Run spectra.
from .mains_figure import run_axis_ticks
from .policies import policy_artifact_name, report_policy
from .report_model import planned_run_count


# Fixed radius of the phase diagnostic's mean arrows: direction only, the length means nothing (issue #877).
_ARROW_RADIUS = 0.9
WIDTH, HEIGHT, DPI = 10.0, 4.1666666667, 100
# Height of the four-row appendix figures (Morlet and stitched atlas): 828 px at the fixed 720 px width,
# inside the 300-900 px SVG bound (validation.py) and the A4 print area with its caption.
APPENDIX_TALL_HEIGHT = 11.5
BLUE, GREEN, RED = "#2563eb", "#15803d", "#dc2626"
# pm615: the colour of a harmonic, the same as the harmonic colours of the other figures (blue 1st, green 2nd, orange 3rd).
HARMONIC_COLORS = {1: "#2563eb", 2: "#0f766e", 3: "#b45309"}
_ORDINAL = {1: "1st", 2: "2nd", 3: "3rd"}
REFERENCE_COLOR = "#7c3aed"
DISTRIBUTION_Y_LIMITS_DB = (-40.0, 40.0)
SECTION_ID = "spectral-spatial-time-frequency-results"
CHART_IDS = (
    "publication_welch_psd_wireless", "publication_welch_psd_sd",
    "publication_spatial_topographies_sd", "publication_spatial_topographies_wireless",
    "publication_effect_maps_sd", "publication_effect_maps_wireless",
    "publication_run_distributions", "publication_cyton_daisy_phase",
    "publication_run_frequency_wireless", "publication_run_frequency_sd",
    "publication_morlet_wireless", "publication_morlet_sd",
    "publication_stitched_wireless", "publication_stitched_sd",
)


_RECORDING_NAME = {"sd": "SD-card", "wireless": "Live-stream"}


def _read_json(authority: dict, key: str) -> tuple[dict, dict]:
    artifact = authority["artifacts"].get(key)
    if not artifact:
        raise ReportError("source_artifact_mismatch", f"Missing saved visualization descriptor: {key}")
    try:
        value = json.loads(artifact["path"].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError("source_artifact_mismatch", f"Invalid saved visualization descriptor: {key}") from exc
    return value, artifact


def run_frequency_figures(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    """Main Figures 8 and 9: the condition-specific Run x frequency overview, one per recording."""

    results = []
    descriptor, descriptor_artifact = _read_json(authority, "visualizations/run_condition_frequency_heatmaps.v1.json")
    frequency, frequency_artifact = _array(authority, descriptor["array_metadata"]["frequency_hz"])
    power, power_artifact = _array(authority, descriptor["array_metadata"]["power_db"])
    for stream_index, stream_name in enumerate(descriptor["stream_order"]):
        chart_id = f"publication_run_frequency_{stream_name}"
        chart = _chart(report_id, chart_id, [
            _trace(descriptor_artifact, "/color_domains_db", descriptor["color_domains_db"]),
            _trace(frequency_artifact, "/", f"shape={list(frequency.shape)}"),
            _trace(power_artifact, "/", f"shape={list(power.shape)}"),
        ])
        limit = 125.0 if stream_name == "sd" else 62.5
        selected_frequency = frequency <= limit
        domain = descriptor["color_domains_db"][stream_name]
        # PM pm446 item 6: the Run axis holds the saved Runs only (one column each), not 24 slots.
        saved_runs = power.shape[0] if polish.RUN_AXIS_FROM_SAVED_RUNS else None
        with _style():
            fig, axes = plt.subplots(4, 1, figsize=(WIDTH, 8.5), dpi=DPI, sharex=True, sharey=True)
            for condition_index, axis in enumerate(axes.flat):
                image = axis.imshow(
                    power[:, stream_index, condition_index, :][:, selected_frequency].T,
                    origin="lower", aspect="auto",
                    extent=[
                        *((0.5, saved_runs + 0.5) if saved_runs else (1, descriptor["run_count"])),
                        frequency[selected_frequency][0], frequency[selected_frequency][-1],
                    ],
                    cmap="magma", vmin=domain[0], vmax=domain[1], rasterized=True,
                    interpolation="nearest",
                )
                axis.set_title(f"{descriptor['condition_order_hz'][condition_index]} Hz condition")
                axis.set_ylabel("Frequency (Hz)")
                if saved_runs:
                    axis.set_xticks(run_axis_ticks(saved_runs))
                    axis.set_xlim(0.5, saved_runs + 0.5)
                else:
                    axis.set_xticks([1, 6, 12, 18, 24])
            axes[-1].set_xlabel("Accepted Run")
            # Same R18-03 fix as the spatial-topography panels above: adjust the
            # panel layout first, then give the colour bar its own reserved,
            # disjoint axes.
            fig.subplots_adjust(left=0.10, right=0.85, top=0.92, bottom=0.08, hspace=0.30)
            cax = fig.add_axes((0.88, 0.12, 0.02, 0.76))
            fig.colorbar(image, cax=cax, label="PSD (dB re 1 µV²/Hz)")
            _assert_colorbar_disjoint(chart["chart_id"], cax, axes.flat)
            fig.suptitle(f"{'SD-card' if stream_name == 'sd' else 'Live-stream'} condition-specific Run × frequency overview (0–{limit:g} Hz)")
            # pm578: 300 dpi so each 0.25 Hz bin gets at least one image pixel (no visible pixelation).
            results.append((chart, _svg(fig, chart, expected_raster_images=4, dpi=300)))
    return results



def _array(authority: dict, metadata: dict) -> tuple[np.ndarray, dict]:
    relative = str(metadata.get("path") or "")
    key = "visualizations/" + relative.removeprefix("figure_data/")
    artifact = authority["artifacts"].get(key)
    if not artifact:
        raise ReportError("source_artifact_mismatch", f"Missing saved visualization array: {key}")
    try:
        value = np.load(artifact["path"], allow_pickle=False)
    except (OSError, ValueError) as exc:
        raise ReportError("source_artifact_mismatch", f"Invalid saved visualization array: {key}") from exc
    if list(value.shape) != metadata.get("shape") or value.dtype.str != metadata.get("dtype"):
        raise ReportError("source_artifact_mismatch", f"Saved visualization array contract failed: {key}")
    return value, artifact


def _trace(artifact: dict, pointer: str, value: object) -> dict:
    return {
        "field_id": pointer.strip("/").replace("/", ".") or "saved_figure_data",
        "saved_source_value": value,
        "display_formatted_value": str(value),
        "source_artifact_key": artifact.get("source_file"),
        "source_field_or_json_pointer": pointer,
        "source_status": "available_in_saved_source",
    }


_EMBEDDED_PNG_RE = re.compile(r'href="data:image/png;base64,([^"]+)"')


def _assert_nonblank_raster_panels(chart_id: str, body: str, expected_minimum: int) -> None:
    """Guard against R18-02: a saved figure whose raster colour data was lost in
    export must never be delivered as if it still showed a populated panel."""

    payloads = _EMBEDDED_PNG_RE.findall(body)
    if len(payloads) < expected_minimum:
        raise ReportError(
            "publication_figure_blank_panel",
            f"{chart_id}: expected at least {expected_minimum} embedded raster "
            f"panel(s), found {len(payloads)} in the serialized SVG",
        )
    for index, payload in enumerate(payloads):
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", payload))
            with Image.open(BytesIO(raw)) as image:
                pixels = np.asarray(image.convert("RGBA"), dtype=np.float64)
        except Exception as exc:  # noqa: BLE001 - any decode failure means an unusable panel
            raise ReportError(
                "publication_figure_blank_panel",
                f"{chart_id}: embedded raster panel {index} could not be decoded",
            ) from exc
        visible = pixels[..., 3] > 0
        colour_channels = pixels[..., :3]
        variation = float(np.std(colour_channels[visible])) if visible.any() else 0.0
        if not visible.any() or variation < 1e-6:
            raise ReportError(
                "publication_figure_blank_panel",
                f"{chart_id}: embedded raster panel {index} has no visible colour "
                "data (blank/all-white panel)",
            )


def _assert_colorbar_disjoint(chart_id: str, colorbar_axes, panel_axes) -> None:
    """Guard against R18-03: the colour bar must occupy its own reserved space,
    never a bounding box that intersects a data panel."""

    cbox = colorbar_axes.get_position()
    for axis in panel_axes:
        pbox = axis.get_position()
        overlap_x = min(cbox.x1, pbox.x1) - max(cbox.x0, pbox.x0)
        overlap_y = min(cbox.y1, pbox.y1) - max(cbox.y0, pbox.y0)
        if overlap_x > 0 and overlap_y > 0:
            raise ReportError(
                "publication_figure_colorbar_overlap",
                f"{chart_id}: colour bar bounding box overlaps a data panel",
            )


def _svg(fig, chart: dict, expected_raster_images: int = 0, dpi: int | None = None) -> str:
    width = 720
    height = max(300, round(width * fig.get_figheight() / fig.get_figwidth()))
    chart["svg_dimensions"] = {"width": width, "height": height, "view_box": f"0 0 {width} {height}"}
    stream = io.StringIO()
    fig.savefig(
        stream,
        format="svg",
        dpi=dpi or DPI,
        metadata={"Date": None, "Creator": "Experiment 1 deterministic report renderer"},
        facecolor="white",
    )
    plt.close(fig)
    value = stream.getvalue()
    body = value[value.index("<svg"):]
    body = re.sub(
        r"<svg[^>]*>",
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" data-chart-identity="{escape(chart["chart_identity"], quote=True)}">',
        body,
        count=1,
    )
    body = body.replace("xlink:href=", "href=")
    if expected_raster_images:
        _assert_nonblank_raster_panels(chart["chart_id"], body, expected_raster_images)
    traces = "".join(
        f'<metadata data-source-file="{escape(str(item["source_artifact_key"]), quote=True)}" data-source-field="{escape(item["source_field_or_json_pointer"], quote=True)}"/>'
        for item in chart["data"]
    )
    return body.replace(">", ">" + traces, 1)


def harmonic_line_label(marker: dict, coordinate_key: str) -> str:
    """pm615: the harmonic and its origin, e.g. ``2nd 106.628 (from 143.372)``; ``from`` only where the line folded."""

    coordinate = float(marker[coordinate_key])
    physical = float(marker["physical_frequency_hz"])
    text = f"{_ORDINAL[int(marker['harmonic'])]} {coordinate:g}"
    if abs(coordinate - physical) > 5e-4:
        text += f" (from {physical:g})"
    return text


def draw_panel_line_labels(axis, markers: list[dict], references: tuple, limit: float, coordinate_key: str, fontsize: float = 6.0) -> list:
    """pm615: label every target and reference line of one panel so that no label is clipped or overlaps another.

    Labels are rotated text, anchored at the top (target lines) or the bottom (reference lines). They are
    laid out left to right at the width of one text line, pushed apart where lines are close and kept inside
    the panel at the edges; a line keeps its own colour, so a label moved a little off its line is still clear.
    Presentation only: it draws values already read from the saved figure data.
    """

    items = [
        (float(m[coordinate_key]), harmonic_line_label(m, coordinate_key), HARMONIC_COLORS.get(int(m["harmonic"]), "#334155"), "top")
        for m in markers
    ] + [(float(r), f"{r:g}", REFERENCE_COLOR, "bottom") for r in references]
    axes_width_in = max(1e-6, axis.get_window_extent().width / axis.figure.dpi)
    width = (fontsize * 1.35 / 72.0) / axes_width_in * limit
    items.sort(key=lambda item: item[0])
    # a label sits just to the right of its line, so the line does not run through the text
    centres = [min(max(x + 0.65 * width, width / 2), limit - width / 2) for x, *_ in items]
    for i in range(1, len(centres)):
        centres[i] = max(centres[i], centres[i - 1] + width)
    for i in range(len(centres) - 1, -1, -1):
        upper = limit - width / 2 if i == len(centres) - 1 else centres[i + 1] - width
        centres[i] = min(centres[i], upper)
    texts = []
    for centre, (_, text, color, anchor) in zip(centres, items):
        top = anchor == "top"
        texts.append(axis.text(
            centre, 0.97 if top else 0.03, text, transform=axis.get_xaxis_transform(), fontsize=fontsize,
            color=color, ha="center", va="top" if top else "bottom", rotation=90, clip_on=False,
            bbox={"facecolor": "white", "alpha": 0.85, "edgecolor": "none", "pad": 0.3},
        ))
    return texts


def _chart(report_id: str, chart_id: str, data: list[dict]) -> dict:
    return {
        "chart_id": chart_id,
        "status": "rendered_from_saved_values",
        "chart_specification_id": "experiment1_publication_matplotlib_agg.v4",
        "data": data,
        "policy_source": {
            "source_artifact_key": policy_artifact_name(ORDINARY_REPORT_POLICY_ID),
            "source_field_or_json_pointer": "/svg_policy/publication_visualizations",
        },
        "chart_identity": f"{report_id}:{chart_id}",
    }


def _style():
    return plt.rc_context({
        "font.family": "DejaVu Sans", "font.size": 8.0,
        "axes.titlesize": 9.0, "axes.labelsize": 8.0,
        "lines.linewidth": 1.25, "lines.markersize": 4.0,
        "svg.fonttype": "none", "svg.hashsalt": "experiment1-publication-v2",
        "figure.dpi": DPI, "savefig.dpi": DPI,
    })


def build_publication_figure_charts(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    """Read only saved figure_data and render the complete publication suite."""

    report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"]["publication_visualizations"]
    results = []

    descriptor, descriptor_artifact = _read_json(authority, "visualizations/welch_psd_overlay.v1.json")
    frequency, frequency_artifact = _array(authority, descriptor["array_metadata"]["frequency_hz"])
    power, power_artifact = _array(authority, descriptor["array_metadata"]["power_db"])
    for stream_index, pathway in enumerate(("wireless", "sd")):
        chart = _chart(report_id, f"publication_welch_psd_{pathway}", [
            _trace(descriptor_artifact, "/schema_version", descriptor["schema_version"]),
            _trace(frequency_artifact, "/", f"shape={list(frequency.shape)}"),
            _trace(power_artifact, "/", f"shape={list(power.shape)}"),
        ])
        limit = 62.5 if pathway == "wireless" else 125.0
        selected_frequency = frequency <= limit
        path_label = "Live stream 125 samples/s" if pathway == "wireless" else "SD-card 250 samples/s"
        color = BLUE if pathway == "wireless" else GREEN
        coordinate_key = "wireless_alias_hz" if pathway == "wireless" else "sd_coordinate_hz"
        # pm574 B3: one vertical scale shared by the four panels (so heights compare), units
        # "dB re 1 µV²/Hz", and every target coordinate of that refresh rate marked and labelled.
        all_shown = power[stream_index, :, selected_frequency]
        all_finite = all_shown[np.isfinite(all_shown)]
        shared_ylim = None
        if all_finite.size:
            visible_min = float(np.min(all_finite))
            visible_max = float(np.max(all_finite))
            span = max(1.0, visible_max - visible_min)
            shared_ylim = (
                5.0 * np.floor((visible_min - 0.05 * span) / 5.0),
                5.0 * np.ceil((visible_max + 0.10 * span) / 5.0),
            )
        # Issue #877 (pm725, option (b)): the fifth panel is a DISPLAY average of the four saved per-condition
        # curves (display_mean_psd_db, one of the two functions the architecture test names); labelled as such.
        conditions = list(descriptor["condition_order_hz"])
        reference_lines = (25.0, 31.25) + ((93.75,) if pathway == "sd" else ())
        panel_labels = []
        with _style():
            fig, axes = plt.subplots(5, 1, figsize=(WIDTH, 10.5), dpi=DPI, sharex=True, sharey=True)
            for index, (axis, condition) in enumerate(zip(axes[:4], conditions, strict=True)):
                shown = power[stream_index, index, selected_frequency]
                axis.plot(frequency[selected_frequency], shown, color=color, label=path_label)
                axis.axvline(50.0, color="#64748b", linestyle=":", linewidth=0.9, label="50-Hz mains" if index == 0 else None)
                for line_index, reference in enumerate(reference_lines):
                    axis.axvline(
                        reference, color=REFERENCE_COLOR, linestyle=(0, (1, 2)), linewidth=0.7,
                        label="25 / 31.25 Hz lines" if index == 0 and line_index == 0 else None,
                    )
                panel_markers = descriptor["markers_by_condition"][str(condition)]
                for marker in panel_markers:
                    axis.axvline(
                        float(marker[coordinate_key]), color=HARMONIC_COLORS.get(int(marker["harmonic"]), "#334155"),
                        linestyle="--", linewidth=0.9, alpha=0.8,
                    )
                panel_labels.append((axis, panel_markers))
                if shared_ylim is not None:
                    axis.set_ylim(*shared_ylim)
                axis.set_title(f"{condition} Hz refresh setting", loc="left")
                axis.set_xlim(0, limit)
                axis.set_ylabel("PSD\n(dB re 1 µV²/Hz)")
                axis.grid(alpha=0.18)
                if index == 0:
                    # pm615: the legend sits above the top right of the first panel, where it hides no data or label;
                    # one entry per harmonic says what the colour of a target line means.
                    handles, labels = axis.get_legend_handles_labels()
                    for harmonic, ordinal in _ORDINAL.items():
                        handles.append(axis.axvline(np.nan, color=HARMONIC_COLORS[harmonic], linestyle="--", linewidth=0.9))
                        labels.append(f"{ordinal} harmonic target")
                    axis.legend(handles, labels, loc="lower right", bbox_to_anchor=(1.0, 1.0), ncol=3, fontsize=6.5, frameon=False)
            overall = axes[4]
            overall.plot(
                frequency[selected_frequency], display_mean_psd_db(power[stream_index, :, selected_frequency]),
                color=color,
            )
            overall.axvline(50.0, color="#64748b", linestyle=":", linewidth=0.9)
            for reference in reference_lines:
                overall.axvline(reference, color=REFERENCE_COLOR, linestyle=(0, (1, 2)), linewidth=0.7)
            if shared_ylim is not None:
                overall.set_ylim(*shared_ylim)
            overall.set_title("All conditions (whole campaign)", loc="left")
            overall.text(
                0.99, 0.95, "display average of the four saved per-condition curves\n(equal weight, mean in linear power, shown in dB)",
                transform=overall.transAxes, fontsize=6.5, ha="right", va="top", color="#334155",
            )
            overall.set_xlim(0, limit)
            overall.set_ylabel("PSD\n(dB re 1 µV²/Hz)")
            overall.grid(alpha=0.18)
            panel_labels.append((overall, []))
            axes[-1].set_xlabel("Recorded frequency (Hz)")
            fig.suptitle(f"{path_label}: Welch power spectral density")
            fig.tight_layout()
            for axis, panel_markers in panel_labels:
                draw_panel_line_labels(axis, panel_markers, reference_lines, limit, coordinate_key)
            results.append((chart, _svg(fig, chart)))

    descriptor, descriptor_artifact = _read_json(authority, "visualizations/spatial_topographies.v1.json")
    grid, grid_artifact = _array(authority, descriptor["array_metadata"]["grid"])
    extent, _ = _array(authority, descriptor["array_metadata"]["extent"])
    sensors, sensor_artifact = _array(authority, descriptor["array_metadata"]["sensor_coordinates"])
    harmonic_labels = {1: "Fundamental", 2: "Second harmonic", 3: "Third harmonic"}
    for pathway in ("sd", "wireless"):
        selected_maps = [
            (index, metadata)
            for index, metadata in enumerate(descriptor["map_order"])
            if metadata.get("kind") == "active_target_power" and metadata.get("stream") == pathway
        ]
        selected_maps.sort(key=lambda item: (int(item[1]["harmonic"]), int(item[1]["active_condition_hz"])))
        chart = _chart(report_id, f"publication_spatial_topographies_{pathway}", [
            _trace(descriptor_artifact, f"/color_domains_db/{pathway}_components", descriptor["color_domains_db"][f"{pathway}_components"]),
            _trace(grid_artifact, "/", f"shape={list(grid.shape)}"),
            _trace(sensor_artifact, "/", f"shape={list(sensors.shape)}"),
        ])
        domain = descriptor["color_domains_db"][f"{pathway}_components"]
        with _style():
            fig, axes = plt.subplots(3, 4, figsize=(WIDTH, 8.4), dpi=DPI)
            for axis, (grid_index, metadata) in zip(axes.flat, selected_maps, strict=True):
                image = axis.imshow(grid[grid_index], origin="lower", extent=extent, cmap="viridis", vmin=domain[0], vmax=domain[1], rasterized=True)
                axis.scatter(sensors[:, 0], sensors[:, 1], s=7, c="black")
                axis.set_title(
                    f"{metadata['active_condition_hz']} Hz refresh\nrecorded at {metadata['target_frequency_hz']:g} Hz",
                    fontsize=8,
                )
                axis.set_aspect("equal")
                axis.axis("off")
            for harmonic, row_axes in enumerate(axes, 1):
                row_axes[0].text(-0.28, 0.5, harmonic_labels[harmonic], rotation=90, va="center", ha="center", transform=row_axes[0].transAxes, fontsize=9, fontweight="bold")
            # Reserve the colour-bar's column *before* placing it (R18-03): a
            # subplots_adjust issued after fig.colorbar re-expands the panels
            # back into the space already given to the colour bar, causing the
            # overlap the review found. Adjust first, then give the bar its own
            # disjoint axes so panels and colour bar can never intersect.
            fig.subplots_adjust(left=0.09, right=0.85, top=0.90, bottom=0.06, wspace=0.20, hspace=0.34)
            cax = fig.add_axes((0.88, 0.10, 0.02, 0.74))
            fig.colorbar(image, cax=cax, label="Target power (dB re 1 µV²)")
            _assert_colorbar_disjoint(chart["chart_id"], cax, axes.flat)
            fig.suptitle(f"{'SD-card' if pathway == 'sd' else 'Live-stream'} active-condition spatial maps")
            results.append((chart, _svg(fig, chart, expected_raster_images=len(selected_maps))))

    effect_grid, effect_artifact = _array(authority, descriptor["array_metadata"]["effect_grid"])
    effect_domain = descriptor["effect_color_domain_db"]
    for pathway in ("sd", "wireless"):
        selected_effects = [
            (index, metadata)
            for index, metadata in enumerate(descriptor["effect_map_order"])
            if metadata.get("stream") == pathway
        ]
        selected_effects.sort(key=lambda item: (int(item[1]["harmonic"]), int(item[1]["active_condition_hz"])))
        chart = _chart(report_id, f"publication_effect_maps_{pathway}", [
            _trace(descriptor_artifact, "/effect_color_domain_db", effect_domain),
            _trace(effect_artifact, "/", f"shape={list(effect_grid.shape)}"),
            _trace(sensor_artifact, "/", f"shape={list(sensors.shape)}"),
        ])
        evaluable = [m for _, m in selected_effects if m.get("status") == "evaluable"]
        with _style():
            fig, axes = plt.subplots(3, 4, figsize=(WIDTH, 8.4), dpi=DPI)
            image = None
            for axis, (grid_index, metadata) in zip(axes.flat, selected_effects, strict=True):
                title = f"{metadata['active_condition_hz']} Hz refresh\nrecorded at {metadata['target_frequency_hz']:g} Hz"
                if metadata.get("status") == "evaluable":
                    image = axis.imshow(effect_grid[grid_index], origin="lower", extent=extent, cmap="RdYlBu_r", vmin=effect_domain[0], vmax=effect_domain[1], rasterized=True)
                    axis.scatter(sensors[:, 0], sensors[:, 1], s=7, c="black")
                else:
                    axis.text(0.5, 0.5, "not evaluable:\nno collision-safe\ncontrol", ha="center", va="center", transform=axis.transAxes, fontsize=8, color="#475569")
                    axis.set_facecolor("#e2e8f0")
                axis.set_title(title, fontsize=8)
                axis.set_aspect("equal")
                axis.set_xticks([])
                axis.set_yticks([])
                for spine in axis.spines.values():
                    spine.set_visible(False)
            for harmonic, row_axes in enumerate(axes, 1):
                row_axes[0].text(-0.28, 0.5, harmonic_labels[harmonic], rotation=90, va="center", ha="center", transform=row_axes[0].transAxes, fontsize=9, fontweight="bold")
            fig.subplots_adjust(left=0.09, right=0.85, top=0.90, bottom=0.06, wspace=0.20, hspace=0.34)
            if image is not None:
                cax = fig.add_axes((0.88, 0.10, 0.02, 0.74))
                fig.colorbar(image, cax=cax, label="Effect: refresh on minus control (dB)")
                _assert_colorbar_disjoint(chart["chart_id"], cax, axes.flat)
            fig.suptitle(f"{'SD-card' if pathway == 'sd' else 'Live-stream'} effect maps (refresh on minus control)")
            results.append((chart, _svg(fig, chart, expected_raster_images=len(evaluable))))

    descriptor, descriptor_artifact = _read_json(authority, "visualizations/run_distributions.v1.json")
    values, values_artifact = _array(authority, descriptor["array_metadata"]["values_db"])
    jitter, _ = _array(authority, descriptor["array_metadata"]["deterministic_jitter"])
    chart = _chart(report_id, "publication_run_distributions", [
        _trace(descriptor_artifact, "/n_runs", descriptor["n_runs"]),
        _trace(values_artifact, "/", f"shape={list(values.shape)}"),
    ])
    with _style():
        # R21: one panel per predicted frequency (refresh rate x harmonic), SD card and live
        # stream side by side. pm574 B2: one vertical scale per harmonic row (round 5 dB steps,
        # always including 0), a y label with units on every panel, and every Run beyond the
        # whiskers labelled with its Run number (named in the caption and the text).
        conditions = sorted({int(row["active_condition_hz"]) for row in descriptor["series"]})
        run_labels = [f"Run {index + 1}" for index in range(values.shape[1])]
        fig, axes = plt.subplots(3, len(conditions), figsize=(WIDTH, 9.6), dpi=DPI)
        flagged: list[str] = []
        for harmonic in (1, 2, 3):
            # pm575 item 3: the row's one scale is set by the whiskers (the Tukey 1.5 x box rule) of
            # every panel in the row, in round 5 dB steps and always including 0; a Run beyond it
            # is drawn at the edge as a triangle with its value printed. Nothing is removed (P:115).
            whisker_values: list[float] = []
            for index, row in enumerate(descriptor["series"]):
                if int(row["harmonic"]) != harmonic:
                    continue
                series = np.asarray(values[index], dtype=float).ravel()
                series = series[np.isfinite(series)]
                if series.size:
                    stats = matplotlib.cbook.boxplot_stats(series, whis=1.5)[0]
                    whisker_values += [float(stats["whislo"]), float(stats["whishi"])]
            row_low = min(0.0, 5.0 * np.floor(min(whisker_values) / 5.0)) if whisker_values else -5.0
            row_high = max(0.0, 5.0 * np.ceil(max(whisker_values) / 5.0)) if whisker_values else 5.0
            if row_high <= row_low:
                row_high = row_low + 5.0
            for column, condition in enumerate(conditions):
                axis = axes[harmonic - 1][column]
                by_stream = {
                    row["stream"]: index
                    for index, row in enumerate(descriptor["series"])
                    if int(row["harmonic"]) == harmonic and int(row["active_condition_hz"]) == condition
                }
                shown = [stream for stream in ("wireless", "sd") if stream in by_stream]
                if not shown:
                    axis.axis("off")
                    continue
                data = [values[by_stream[stream]] for stream in shown]
                positions = np.arange(1, len(shown) + 1)
                drawn = axis.boxplot(data, positions=positions, widths=0.5, whis=1.5, showfliers=False, medianprops={"color": "black", "linewidth": 1.4})
                whisker_ends = [line.get_ydata() for line in drawn["whiskers"]]
                for slot, (position, stream) in enumerate(zip(positions, shown, strict=True)):
                    color = BLUE if stream == "wireless" else GREEN
                    series = np.asarray(values[by_stream[stream]], dtype=float)
                    inside = (series >= row_low) & (series <= row_high)
                    axis.scatter((position + jitter)[inside], series[inside], color=color, s=9, alpha=0.75)
                    lower_end = float(np.min(whisker_ends[2 * slot]))
                    upper_end = float(np.max(whisker_ends[2 * slot + 1]))
                    for run_index, value in enumerate(series):
                        if not np.isfinite(value):
                            continue
                        if value > row_high or value < row_low:
                            edge = row_high if value > row_high else row_low
                            axis.scatter(
                                [position + jitter[run_index]], [edge], color=color, s=22,
                                marker="^" if value > row_high else "v", clip_on=False, zorder=4,
                            )
                            axis.annotate(
                                f"{run_labels[run_index]}: {value:+.1f} dB", (position + jitter[run_index], edge),
                                xytext=(4, -3 if value > row_high else 3), textcoords="offset points", fontsize=5.5,
                                va="top" if value > row_high else "bottom",
                            )
                        elif value < lower_end or value > upper_end:
                            axis.annotate(
                                run_labels[run_index], (position + jitter[run_index], value),
                                xytext=(4, 0), textcoords="offset points", fontsize=6, va="center",
                            )
                        if value < lower_end or value > upper_end:
                            flagged.append(
                                f"{run_labels[run_index]}, {'live stream' if stream == 'wireless' else 'SD card'}, "
                                f"{condition} Hz {harmonic_labels[harmonic].lower()}: {value:+.1f} dB"
                            )
                axis.set_ylim(row_low, row_high)
                axis.axhline(0.0, color="#64748b", linewidth=0.8)
                axis.set_xticks(positions, ["SD card" if stream == "sd" else "Live stream" for stream in shown], fontsize=6)
                axis.set_title(f"{condition} Hz, {harmonic_labels[harmonic]}", fontsize=7)
                axis.set_ylabel("Effect (dB)", fontsize=6)
                axis.tick_params(axis="y", labelsize=6)
                axis.grid(axis="y", alpha=0.2)
        fig.suptitle("Run-level effect (refresh on minus control), one panel per predicted frequency")
        fig.tight_layout()
        chart["caption_addendum"] = (
            "Runs beyond the whiskers: " + "; ".join(flagged) + ". A single Run this far from the others "
            "can move a mean; the leave-one-Run-out table shows by how much."
            if flagged else "No Run lies beyond the whiskers."
        ) + (
            " A Run beyond the row's scale is drawn as a triangle at the edge of its panel with its value "
            "printed beside it; no Run is removed."
        )
        results.append((chart, _svg(fig, chart)))

    results.extend(run_frequency_figures(authority, report_id))

    if "visualizations/cyton_daisy_phase.v1.json" not in authority["artifacts"]:
        return results
    descriptor, descriptor_artifact = _read_json(authority, "visualizations/cyton_daisy_phase.v1.json")
    phase, phase_artifact = _array(authority, descriptor["array_metadata"]["relative_phase_radians"])
    magnitude, magnitude_artifact = _array(authority, descriptor["array_metadata"]["magnitude_uv"])
    radius, radius_artifact = _array(authority, descriptor["array_metadata"]["display_magnitude_relative"])
    chart = _chart(report_id, "publication_cyton_daisy_phase", [
        _trace(descriptor_artifact, "/theoretical_4ms_reference_degrees", descriptor["theoretical_4ms_reference_degrees"]),
        _trace(phase_artifact, "/", f"shape={list(phase.shape)}"),
        _trace(magnitude_artifact, "/", f"shape={list(magnitude.shape)}"),
        _trace(radius_artifact, "/", f"shape={list(radius.shape)}"),
    ])
    reference_degrees = float(descriptor["theoretical_4ms_reference_degrees"])
    with _style():
        # Report-presentation fix R8 (2026-12-12): the legend has its own column to the right of the
        # dial, so it can no longer cover the title; the reference line names its time and its angle
        # (one 50 Hz cycle is 20 ms = 360 degrees; a unit conversion of the saved reference only).
        fig = plt.figure(figsize=(WIDTH, 6.0), dpi=DPI)
        axis = fig.add_axes((0.05, 0.08, 0.50, 0.78), projection="polar")
        axis.scatter(phase[:8], radius[:8], color=RED, label="CH1–CH8 Cyton board")
        axis.scatter(phase[8:], radius[8:], color=BLUE, label="CH9–CH16 Daisy board")
        reference = np.deg2rad(reference_degrees)
        axis.plot(
            [reference, reference], [0, 1], color="#111827", linestyle="--",
            label=f"reference: {reference_degrees / 360.0 * 20.0:g} ms = {reference_degrees:g}° at 50 Hz",
        )
        # Issue #877 (pm725, option (b); review S877-1): direction only. The arrow is drawn at a FIXED radius, so its
        # length carries no information (the dots' distance is relative 50 Hz strength; the arrow has no such meaning).
        # One mean-vector arrow per board, a DISPLAY average of the saved
        # per-channel phases (display_mean_phase_vector); its angle in degrees and milliseconds is in the legend.
        for name, values, color in (("Cyton", phase[:8], RED), ("Daisy", phase[8:], BLUE)):
            angle, _agreement = display_mean_phase_vector(values)
            degrees = float(np.rad2deg(angle))
            axis.annotate(
                "", xy=(angle, _ARROW_RADIUS), xytext=(0.0, 0.0),
                arrowprops={"arrowstyle": "-|>", "color": color, "linewidth": 2.2, "shrinkA": 0, "shrinkB": 0},
            )
            axis.plot(
                [], [], color=color, linewidth=2.2,
                label=f"{name} mean: {degrees:.1f}° = {degrees / 360.0 * 20.0:.2f} ms",
            )
        axis.plot([], [], color="none", label="mean arrows: direction only (fixed length), display average of the saved per-channel angles")
        axis.set_rlabel_position(22.5)
        axis.set_ylim(0.0, 1.0)
        fig.suptitle("Cyton–Daisy 50 Hz phase timing diagnostic", x=0.30, y=0.97)
        fig.legend(*axis.get_legend_handles_labels(), loc="center left", bbox_to_anchor=(0.62, 0.5), fontsize=8, frameon=False)
        results.append((chart, _svg(fig, chart)))

    descriptor, descriptor_artifact = _read_json(authority, "visualizations/morlet_power.v1.json")
    # B follow-on: the analysis saves the epoch/Run counts behind each panel. A
    # panel or slot resting on fewer than the full count says so; a descriptor saved
    # before the counts existed is drawn as before (every count then was full).
    epoch_counts = descriptor.get("averaged_epoch_count") or {}
    occurrence_counts = descriptor.get("occurrence_run_count") or {}
    # one condition holds 24 ten-second epochs in every planned Run: 576 at the 24 planned Runs
    full_epochs = planned_run_count(authority) * EXPERIMENT1_DESIGN.epochs_per_condition_per_run
    for stream in ("wireless", "sd"):
        frequency, frequency_artifact = _array(authority, descriptor["array_metadata"][f"{stream}_frequency_hz"])
        time, time_artifact = _array(authority, descriptor["array_metadata"][f"{stream}_time_seconds"])
        averaged, averaged_artifact = _array(authority, descriptor["array_metadata"][f"{stream}_averaged_power_db"])
        chart = _chart(report_id, f"publication_morlet_{stream}", [
            _trace(descriptor_artifact, "/baseline", "none"),
            _trace(frequency_artifact, "/", f"shape={list(frequency.shape)}"),
            _trace(time_artifact, "/", f"shape={list(time.shape)}"),
            _trace(averaged_artifact, "/", f"shape={list(averaged.shape)}"),
            *(
                [_trace(descriptor_artifact, f"/averaged_epoch_count/{stream}", epoch_counts[stream])]
                if stream in epoch_counts else []
            ),
        ])
        domain = descriptor["color_domain_db"][stream]
        with _style():
            # Report-presentation fix R9 (2026-12-12): one refresh rate per row, full page width, taller.
            fig, axes = plt.subplots(4, 1, figsize=(WIDTH, APPENDIX_TALL_HEIGHT), dpi=DPI, sharex=True, sharey=True)
            for index, axis in enumerate(axes.flat):
                image = axis.imshow(averaged[index], origin="lower", aspect="auto", extent=[time[0], time[-1], frequency[0], frequency[-1]], cmap="magma", vmin=domain[0], vmax=domain[1], rasterized=True)
                axis.axvline(0.0, color="white", linestyle=":", linewidth=0.8)
                title = f"{descriptor['condition_order_hz'][index]} Hz condition"
                if stream in epoch_counts and int(epoch_counts[stream][index]) < full_epochs:
                    title += f" ({int(epoch_counts[stream][index])} of {full_epochs} epochs)"
                axis.set_title(title)
                axis.set_ylabel("Frequency (Hz)")
            axes[-1].set_xlabel("Time within analyzed epoch (s)")
            fig.subplots_adjust(left=0.09, right=0.85, top=0.94, bottom=0.06, hspace=0.30)
            cax = fig.add_axes((0.88, 0.12, 0.02, 0.76))
            fig.colorbar(image, cax=cax, label="Power (dB re 1 µV²)")
            _assert_colorbar_disjoint(chart["chart_id"], cax, axes.flat)
            fig.suptitle(f"{_RECORDING_NAME[stream]} averaged single-epoch Morlet time–frequency power")
            results.append((chart, _svg(fig, chart, expected_raster_images=4)))

        stitched, stitched_artifact = _array(authority, descriptor["array_metadata"][f"{stream}_stitched_power_db"])
        chart = _chart(report_id, f"publication_stitched_{stream}", [
            _trace(descriptor_artifact, "/separator_columns", descriptor["separator_columns"]),
            _trace(stitched_artifact, "/", f"shape={list(stitched.shape)}"),
            *(
                [_trace(descriptor_artifact, f"/occurrence_run_count/{stream}", occurrence_counts[stream])]
                if stream in occurrence_counts else []
            ),
        ])
        domain = descriptor["color_domain_db"][stream]
        with _style():
            # Report-presentation fix R9 (2026-12-12): much taller strips, each with its own frequency ticks.
            fig, axes = plt.subplots(4, 1, figsize=(WIDTH, APPENDIX_TALL_HEIGHT), dpi=DPI, sharex=True)
            columns = stitched.shape[-1]
            for index, axis in enumerate(axes):
                image = axis.imshow(
                    stitched[index], origin="lower", aspect="auto", cmap="magma", vmin=domain[0], vmax=domain[1], rasterized=True,
                    extent=[-0.5, columns - 0.5, float(frequency[0]), float(frequency[-1])],
                )
                axis.set_title(f"{descriptor['condition_order_hz'][index]} Hz condition", loc="left")
                axis.set_ylabel("Frequency (Hz)")
                short = _short_occurrences(occurrence_counts.get(stream), index, planned_run_count(authority))
                if short:
                    axis.text(1.01, 0.5, short, transform=axis.transAxes, fontsize=6, va="center", ha="left")
            axes[-1].set_xlabel("Condition occurrence within Run (24 ten-second source epochs; analyzed interior shown)")
            fig.subplots_adjust(left=0.09, right=0.80, top=0.94, bottom=0.06, hspace=0.30)
            cax = fig.add_axes((0.90, 0.12, 0.02, 0.76))
            fig.colorbar(image, cax=cax, label="Power (dB re 1 µV²)")
            _assert_colorbar_disjoint(chart["chart_id"], cax, axes)
            fig.suptitle(f"{_RECORDING_NAME[stream]} stitched Morlet consistency atlas")
            results.append((chart, _svg(fig, chart, expected_raster_images=4)))
    return results


def display_mean_psd_db(power_db: np.ndarray) -> np.ndarray:
    """Display average for the "All conditions" panel: equal-weight mean over conditions, in linear power, then dB.

    ``power_db`` is (frequencies, conditions) or (conditions,) per frequency, read from the saved Welch figure data;
    the mean runs over the last axis. Presentation only, named in the architecture test's exception (issue #877).
    """

    linear = 10.0 ** (np.asarray(power_db, dtype=float) / 10.0)
    return 10.0 * np.log10(np.mean(linear, axis=-1))


def display_mean_phase_vector(phase_radians: np.ndarray) -> tuple[float, float]:
    """Display average for the phase diagnostic: (mean angle in radians, mean resultant length 0..1) of saved phases.

    Presentation only, named in the architecture test's exception (issue #877).
    """

    vector = np.mean(np.exp(1j * np.asarray(phase_radians, dtype=float)))
    return float(np.angle(vector)), float(np.abs(vector))


def _short_occurrences(counts, condition_index: int, full_runs: int) -> str:
    """Occurrence slots averaged over fewer than the planned Runs, e.g. "occ. 5: 23 Runs"."""

    if not counts:
        return ""
    return "; ".join(
        f"occ. {occurrence + 1}: {int(value)} Runs"
        for occurrence, value in enumerate(counts[condition_index])
        if int(value) < full_runs
    )


__all__ = ["CHART_IDS", "SECTION_ID", "build_publication_figure_charts"]
