from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pytest

from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from eeg.reports.publication_figures import (
    CHART_IDS,
    _assert_colorbar_disjoint,
    _assert_nonblank_raster_panels,
    build_publication_figure_charts,
)
from eeg.reports.policies import report_policy
from eeg.reports.validation import validate_generated_text, validate_svg


def _renderer_owned_policy_strings(value: object, location: str = ""):
    if isinstance(value, dict):
        for key, item in value.items():
            if key != "terminology_policy":
                yield from _renderer_owned_policy_strings(item, f"{location}/{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _renderer_owned_policy_strings(item, f"{location}/{index}")
    elif isinstance(value, str):
        yield location, value


def test_ordinary_renderer_owned_policy_text_avoids_forbidden_active_terms():
    policy = report_policy(ORDINARY_REPORT_POLICY_ID)
    forbidden = policy["terminology_policy"]["forbidden_active_terms"]
    conflicts = [
        f"{location}: {term!r} in {text!r}"
        for location, text in _renderer_owned_policy_strings(policy)
        for term in forbidden
        if re.search(
            rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])",
            text.lower(),
        )
    ]

    assert not conflicts, (
        "Ordinary report policy emits forbidden active terminology:\n"
        + "\n".join(conflicts)
    )


def test_ordinary_generated_text_still_rejects_causal_proof():
    with pytest.raises(
        ReportError,
        match=r"Forbidden active terminology in report\.html: causal proof",
    ) as captured:
        validate_generated_text(
            {"report.html": "<p>This is causal proof.</p>"},
            ORDINARY_REPORT_POLICY_ID,
        )

    assert captured.value.code == "report_publication_failure"


def test_ordinary_html_accepts_inline_svg_internal_fragment_reference():
    html = (
        '<html><body><svg xmlns="http://www.w3.org/2000/svg">'
        '<defs><clipPath id="clip1"><path d="M 0 0 L 1 0 L 1 1 Z"/>'
        '</clipPath></defs><path clip-path="url(#clip1)" d="M 0 0 L 1 1"/>'
        '</svg></body></html>'
    )

    validate_generated_text(
        {"report.html": html},
        ORDINARY_REPORT_POLICY_ID,
    )


@pytest.mark.parametrize(
    "html",
    [
        '<div style="background:url(https://example.com/a.png)"></div>',
        '<div style="background:url(http://example.com/a.png)"></div>',
        '<div style="background:url(data:image/png;base64,AAAA)"></div>',
        '<div style="background:url(file:///tmp/a.png)"></div>',
        '<svg><path clip-path="url(https://example.com/a.svg#clip)"/></svg>',
        '<img src="anything">',
        '<script>window.bad = true</script>',
        '<button onclick="window.bad = true">bad</button>',
        '<a href="https://example.com/">external</a>',
        '<video src="https://example.com/a.mp4"></video>',
    ],
)
def test_ordinary_html_rejects_external_resource_locators(html: str):
    with pytest.raises(ReportError) as captured:
        validate_generated_text(
            {"report.html": html},
            ORDINARY_REPORT_POLICY_ID,
        )

    assert captured.value.code == "report_publication_failure"


def _save(root: Path, name: str, value: np.ndarray) -> dict:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    np.save(path, value, allow_pickle=False)
    return {"path": f"figure_data/{name}", "shape": list(value.shape), "dtype": value.dtype.str}


def _descriptor(root: Path, name: str, value: dict) -> None:
    (root / name).write_text(json.dumps(value), encoding="utf-8")


def _publication_artifacts(tmp_path: Path) -> dict:
    """Synthetic saved figure data for the whole publication suite (shared fixture)."""

    figure = tmp_path / "figure_data"
    figure.mkdir()
    frequency = np.arange(501, dtype="<f8") * 0.25
    power = np.linspace(-30, 10, 2 * 4 * 501, dtype="<f8").reshape(2, 4, 501)
    _descriptor(figure, "welch_psd_overlay.v1.json", {
        "schema_version": "experiment1_welch_psd_overlay.v1",
        "condition_order_hz": [72, 80, 90, 120],
        "markers_by_condition": {str(value): [] for value in (72, 80, 90, 120)},
        "array_metadata": {"frequency_hz": _save(figure, "welch_frequency.npy", frequency), "power_db": _save(figure, "welch_power.npy", power)},
    })
    map_order = [
        {
            "kind": "active_target_power",
            "stream": stream,
            "harmonic": harmonic,
            "active_condition_hz": condition,
            "target_frequency_hz": float(condition * harmonic),
        }
        for harmonic in (1, 2, 3)
        for condition in (72, 80, 90, 120)
        for stream in ("wireless", "sd")
    ] + [
        {"kind": "mains_context", "stream": stream}
        for stream in ("wireless", "sd")
    ]
    grid = np.linspace(-4, 4, 26 * 64 * 64, dtype="<f8").reshape(26, 64, 64)
    sensors = np.column_stack((np.linspace(-0.08, 0.08, 16), np.linspace(0.07, -0.07, 16))).astype("<f8")
    effect_order = [
        {
            "kind": "effect_refresh_minus_control",
            "stream": stream,
            "harmonic": harmonic,
            "active_condition_hz": condition,
            "target_frequency_hz": float(condition * harmonic),
            "status": "not_evaluable" if (harmonic, condition, stream) == (3, 120, "sd") else "evaluable",
        }
        for harmonic in (1, 2, 3)
        for condition in (72, 80, 90, 120)
        for stream in ("wireless", "sd")
    ]
    effect_grid = np.linspace(-6, 6, 24 * 64 * 64, dtype="<f8").reshape(24, 64, 64)
    effect_grid[effect_order.index(effect_order[-1])] = np.nan
    _descriptor(figure, "spatial_topographies.v1.json", {
        "schema_version": "experiment1_spatial_topographies.v1",
        "effect_map_order": effect_order,
        "effect_color_domain_db": [-6.0, 6.0],
        "color_domains_db": {
            "wireless_components": [-4, 4],
            "sd_components": [-4, 4],
            "mains_50_hz": [-4, 4],
        },
        "map_order": map_order,
        "array_metadata": {
            "grid": _save(figure, "topo_grid.npy", grid),
            "effect_grid": _save(figure, "topo_effect_grid.npy", effect_grid),
            "extent": _save(figure, "topo_extent.npy", np.array([-0.1, 0.1, -0.1, 0.1], dtype="<f8")),
            "sensor_coordinates": _save(figure, "topo_sensors.npy", sensors),
        },
    })
    _descriptor(figure, "run_distributions.v1.json", {
        "schema_version": "experiment1_run_distributions.v1", "n_runs": 24,
        "units": "dB active minus equal-weight control",
        "series": [
            {
                "component_id": f"c{condition:03d}_h{harmonic}",
                "active_condition_hz": condition,
                "harmonic": harmonic,
                "stream": stream,
                "wireless_alias_hz": 35.0,
            }
            for harmonic in (1, 2, 3)
            for condition in (72, 80, 90, 120)
            for stream in ("wireless", "sd")
        ],
        "array_metadata": {
            "values_db": _save(figure, "distribution.npy", np.linspace(-2, 3, 24 * 24, dtype="<f8").reshape(24, 24)),
            "deterministic_jitter": _save(figure, "jitter.npy", np.linspace(-0.14, 0.14, 24, dtype="<f8")),
        },
    })
    _descriptor(figure, "run_condition_frequency_heatmaps.v1.json", {
        "schema_version": "experiment1_run_condition_frequency_heatmaps.v1",
        "stream_order": ["wireless", "sd"],
        "condition_order_hz": [72, 80, 90, 120],
        "run_count": 24,
        "color_domains_db": {"wireless": [-40, 10], "sd": [-40, 10]},
        "array_metadata": {
            "frequency_hz": _save(figure, "run_frequency.npy", frequency),
            "power_db": _save(
                figure,
                "run_frequency_power.npy",
                np.linspace(-40, 10, 24 * 2 * 4 * 501, dtype="<f8").reshape(24, 2, 4, 501),
            ),
        },
    })
    _descriptor(figure, "cyton_daisy_phase.v1.json", {
        "schema_version": "experiment1_cyton_daisy_phase.v1",
        "theoretical_4ms_reference_degrees": 72.0,
        "array_metadata": {
            "relative_phase_radians": _save(figure, "phase.npy", np.linspace(-0.2, 1.2, 16, dtype="<f8")),
            "magnitude_uv": _save(figure, "magnitude.npy", np.linspace(1, 2, 16, dtype="<f8")),
            "display_magnitude_relative": _save(figure, "phase_radius.npy", np.linspace(0.5, 1, 16, dtype="<f8")),
        },
    })
    morlet_meta = {}
    for stream, frequencies in (("wireless", 56), ("sd", 116)):
        morlet_meta[f"{stream}_frequency_hz"] = _save(figure, f"{stream}_f.npy", np.arange(5, 5 + frequencies, dtype="<f8"))
        morlet_meta[f"{stream}_time_seconds"] = _save(figure, f"{stream}_t.npy", np.linspace(-4, 4, 100, dtype="<f8"))
        morlet_meta[f"{stream}_averaged_power_db"] = _save(figure, f"{stream}_avg.npy", np.linspace(-20, 20, 4 * frequencies * 100, dtype="<f8").reshape(4, frequencies, 100))
        stitched = np.linspace(-20, 20, 4 * frequencies * 2423, dtype="<f8").reshape(4, frequencies, 2423)
        stitched[:, :, 100::101] = np.nan
        morlet_meta[f"{stream}_stitched_power_db"] = _save(figure, f"{stream}_stitched.npy", stitched)
    _descriptor(figure, "morlet_power.v1.json", {
        "schema_version": "experiment1_morlet_power.v1", "baseline": None,
        "color_domain_db": {"wireless": [-80.0, 80.0], "sd": [-80.0, 80.0]},
        "separator_columns": 23, "condition_order_hz": [72, 80, 90, 120],
        "array_metadata": morlet_meta,
    })
    artifacts = {}
    for path in figure.iterdir():
        key = "visualizations/" + path.name
        artifacts[key] = {"path": path, "source_file": "figure_data/" + path.name, "source_status": "available_in_saved_source"}
    return artifacts


def test_publication_suite_renders_saved_arrays_only_with_fixed_svg_contract(tmp_path: Path):
    artifacts = _publication_artifacts(tmp_path)
    charts = build_publication_figure_charts({"artifacts": artifacts}, "report_20260809_001")
    assert {chart["chart_id"] for chart, _ in charts} == set(CHART_IDS)
    captions = report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"][
        "publication_visualizations"
    ]["figures"]
    assert set(captions) == set(CHART_IDS)
    assert all(
        set(value) == {
            "title", "method", "scope", "units", "stream_condition",
            "limitation",
        }
        for value in captions.values()
    )
    charts_with_internal_fragments = []
    for chart, svg in charts:
        validate_svg(chart, svg, ORDINARY_REPORT_POLICY_ID)
        assert "Experiment 1 deterministic report renderer" in svg
        targets = set(re.findall(r"url\(#([A-Za-z0-9_.:-]+)\)", svg))
        if targets:
            ids = set(re.findall(r'id="([A-Za-z0-9_.:-]+)"', svg))
            assert targets <= ids
            charts_with_internal_fragments.append(chart["chart_id"])
            try:
                validate_generated_text(
                    {"report.html": f"<html><body>{svg}</body></html>"},
                    ORDINARY_REPORT_POLICY_ID,
                )
            except ReportError as exc:
                pytest.fail(
                    f'{chart["chart_id"]} inline SVG was rejected: {exc}'
                )

    assert {
        "publication_welch_psd_wireless",
        "publication_welch_psd_sd",
    } <= set(charts_with_internal_fragments)


def _blank_white_png_data_uri(size: int = 12) -> str:
    from PIL import Image

    image = Image.new("RGBA", (size, size), (255, 255, 255, 255))
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    payload = base64.b64encode(stream.getvalue()).decode("ascii")
    return f'<image href="data:image/png;base64,{payload}"/>'


def _coloured_png_data_uri(size: int = 12) -> str:
    from PIL import Image

    array = (np.linspace(0, 255, size * size * 3, dtype=np.uint8)).reshape(size, size, 3)
    image = Image.fromarray(array, mode="RGB").convert("RGBA")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    payload = base64.b64encode(stream.getvalue()).decode("ascii")
    return f'<image href="data:image/png;base64,{payload}"/>'


# --- R18-02 guard: Figures 7-10 must never deliver a blank raster panel ------


def test_assert_nonblank_raster_panels_rejects_missing_image_resources():
    """Reproduces the exact R18-02 symptom: PyMuPDF found no image resources at
    all on the affected pages. A body with zero embedded raster images must be
    rejected rather than silently accepted as a rendered figure."""

    body = "<svg><rect/></svg>"
    with pytest.raises(ReportError) as captured:
        _assert_nonblank_raster_panels("publication_run_frequency_wireless", body, 4)
    assert captured.value.code == "publication_figure_blank_panel"


def test_assert_nonblank_raster_panels_rejects_all_white_panel():
    """A panel that decodes but carries no visible colour data (all white, as
    the review's contact-sheet inspection found) is exactly the defect this
    guard exists to catch."""

    body = "<svg>" + _blank_white_png_data_uri() + "</svg>"
    with pytest.raises(ReportError) as captured:
        _assert_nonblank_raster_panels("publication_spatial_topographies_sd", body, 1)
    assert captured.value.code == "publication_figure_blank_panel"


def test_assert_nonblank_raster_panels_accepts_populated_panel():
    body = "<svg>" + _coloured_png_data_uri() + "</svg>"
    _assert_nonblank_raster_panels("publication_spatial_topographies_sd", body, 1)


# --- R18-03 guard: the colour bar must never overlap a data panel -----------


def test_assert_colorbar_disjoint_detects_overlap():
    fig = plt.figure(figsize=(4, 3))
    try:
        panel = fig.add_axes((0.10, 0.10, 0.70, 0.80))
        overlapping_cax = fig.add_axes((0.60, 0.10, 0.30, 0.80))
        with pytest.raises(ReportError) as captured:
            _assert_colorbar_disjoint("publication_run_frequency_sd", overlapping_cax, [panel])
        assert captured.value.code == "publication_figure_colorbar_overlap"
    finally:
        plt.close(fig)


def test_assert_colorbar_disjoint_accepts_reserved_column():
    fig = plt.figure(figsize=(4, 3))
    try:
        panel = fig.add_axes((0.10, 0.10, 0.70, 0.80))
        disjoint_cax = fig.add_axes((0.88, 0.10, 0.02, 0.80))
        _assert_colorbar_disjoint("publication_run_frequency_sd", disjoint_cax, [panel])
    finally:
        plt.close(fig)


def test_r20_power_and_effect_map_captions_say_which_is_which():
    assert {"publication_effect_maps_sd", "publication_effect_maps_wireless"} <= set(CHART_IDS)
    figures = report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"]["publication_visualizations"]["figures"]
    for pathway in ("sd", "wireless"):
        power = figures[f"publication_spatial_topographies_{pathway}"]["method"]
        effect = figures[f"publication_effect_maps_{pathway}"]["method"]
        assert "not total power" in power and "not yet saved" not in power
        assert "refresh on minus control" in effect
        assert "not evaluable" in effect


# --- Report-presentation fix (2026-12-12, R8/R9): appendix figure layout -----


def _rendered_figures(tmp_path: Path, monkeypatch) -> tuple[dict, dict]:
    """Render the suite, keeping each figure's layout facts before it is closed."""

    from eeg.reports import publication_figures as module

    original = module._svg
    facts: dict = {}

    def capture(fig, chart, *args, **kwargs):
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        panels = [axis for axis in fig.axes if axis.get_label() != "<colorbar>" and axis.images or axis.name == "polar"]
        legends = [axis.get_legend() for axis in fig.axes if axis.get_legend() is not None] + list(fig.legends)
        title_boxes = [axis.title.get_window_extent(renderer) for axis in fig.axes if axis.get_title()]
        if fig._suptitle is not None:
            title_boxes.append(fig._suptitle.get_window_extent(renderer))
        facts[chart["chart_id"]] = {
            "size": tuple(fig.get_size_inches()),
            "panels": [(axis.get_position(), axis) for axis in panels],
            "legend_boxes": [legend.get_window_extent(renderer) for legend in legends],
            "legend_texts": [text.get_text() for legend in legends for text in legend.get_texts()],
            "title_boxes": title_boxes,
            "yticks": [list(axis.get_yticks()) for axis in panels],
            "ylabels": [axis.get_ylabel() for axis in panels],
        }
        return original(fig, chart, *args, **kwargs)

    monkeypatch.setattr(module, "_svg", capture)
    charts = module.build_publication_figure_charts({"artifacts": _publication_artifacts(tmp_path)}, "report_20260809_001")
    return facts, {chart["chart_id"]: (chart, svg) for chart, svg in charts}


def test_r9_morlet_figures_are_four_rows_one_column_full_width_and_tall(tmp_path: Path, monkeypatch):
    facts, charts = _rendered_figures(tmp_path, monkeypatch)
    for stream in ("wireless", "sd"):
        fact = facts[f"publication_morlet_{stream}"]
        positions = [position for position, _ in fact["panels"]]
        assert len(positions) == 4
        assert len({round(position.x0, 3) for position in positions}) == 1  # one column
        assert len({round(position.y0, 3) for position in positions}) == 4  # four rows
        assert min(position.width for position in positions) > 0.6  # full page width
        width, height = fact["size"]
        assert height > width
        chart, _ = charts[f"publication_morlet_{stream}"]
        assert 300 <= chart["svg_dimensions"]["height"] <= 900


def test_r9_stitched_strips_are_tall_and_carry_frequency_ticks(tmp_path: Path, monkeypatch):
    facts, charts = _rendered_figures(tmp_path, monkeypatch)
    for stream in ("wireless", "sd"):
        fact = facts[f"publication_stitched_{stream}"]
        assert len(fact["panels"]) == 4
        width, height = fact["size"]
        assert height > width
        for ticks, label in zip(fact["yticks"], fact["ylabels"], strict=True):
            assert len(ticks) >= 3
            assert "Hz" in label and "Frequency" in label
        chart, _ = charts[f"publication_stitched_{stream}"]
        assert 300 <= chart["svg_dimensions"]["height"] <= 900


def _overlap(a, b) -> bool:
    return min(a.x1, b.x1) > max(a.x0, b.x0) and min(a.y1, b.y1) > max(a.y0, b.y0)


def test_r8_phase_title_is_not_hidden_by_the_legend_and_reference_is_in_ms_and_degrees(tmp_path: Path, monkeypatch):
    facts, charts = _rendered_figures(tmp_path, monkeypatch)
    fact = facts["publication_cyton_daisy_phase"]
    assert fact["title_boxes"] and fact["legend_boxes"]
    for title in fact["title_boxes"]:
        for legend in fact["legend_boxes"]:
            assert not _overlap(title, legend)
    reference = [text for text in fact["legend_texts"] if "reference" in text]
    assert reference and "4 ms" in reference[0] and "72°" in reference[0] and "50 Hz" in reference[0]
    _, svg = charts["publication_cyton_daisy_phase"]
    assert "nan" not in re.sub(r"<[^>]*>", " ", svg).lower().split()


def test_r8_phase_caption_is_plain_language():
    figures = report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"]["publication_visualizations"]["figures"]
    caption = " ".join(figures["publication_cyton_daisy_phase"].values())
    for words in ("Each dot is one EEG channel", "Cyton", "Daisy", "4 ms", "72 degrees", "20 ms"):
        assert words in caption, words


# --- Issue #877 (pm725 option (b)): display averages, labelled as such ------


def _capture_figures(authority: dict, monkeypatch) -> dict:
    """Render the suite and keep each figure's axes facts (data, titles, legend and text labels)."""

    from eeg.reports import publication_figures as module

    original = module._svg
    facts: dict = {}

    def capture(fig, chart, *args, **kwargs):
        fig.canvas.draw()
        facts[chart["chart_id"]] = {
            "axes": [
                {
                    "title": axis.get_title(loc="left") or axis.get_title(),
                    "lines": [(np.asarray(line.get_xdata(), dtype=float), np.asarray(line.get_ydata(), dtype=float), line.get_label()) for line in axis.lines],
                    "texts": [text.get_text() for text in axis.texts],
                    "annotations": [child for child in axis.get_children() if type(child).__name__ == "Annotation"],
                    "legend": [t.get_text() for t in axis.get_legend().get_texts()] if axis.get_legend() else [],
                    "xlim": axis.get_xlim(),
                    "ylim": axis.get_ylim(),
                }
                for axis in fig.axes
            ],
            "legend": [text.get_text() for legend in fig.legends for text in legend.get_texts()],
            "size": tuple(fig.get_size_inches()),
        }
        return original(fig, chart, *args, **kwargs)

    monkeypatch.setattr(module, "_svg", capture)
    charts = module.build_publication_figure_charts(authority, "report_20260809_001")
    return facts, {chart["chart_id"]: (chart, svg) for chart, svg in charts}


@pytest.mark.parametrize("pathway, stream_index, limit, references", [
    ("wireless", 0, 62.5, (25.0, 31.25)),
    ("sd", 1, 125.0, (25.0, 31.25, 93.75)),
])
def test_877_welch_has_an_all_conditions_panel_that_is_the_equal_weight_linear_mean(
    tmp_path: Path, monkeypatch, pathway, stream_index, limit, references
):
    authority = {"artifacts": _publication_artifacts(tmp_path)}
    facts, charts = _capture_figures(authority, monkeypatch)
    axes = facts[f"publication_welch_psd_{pathway}"]["axes"]
    assert len(axes) == 5
    panel = axes[4]
    assert panel["title"].startswith("All conditions (whole campaign)")
    assert any("display average" in text for text in panel["texts"]), panel["texts"]
    frequency = np.arange(501) * 0.25
    power = np.linspace(-30, 10, 2 * 4 * 501).reshape(2, 4, 501)
    keep = frequency <= limit
    expected = 10.0 * np.log10(np.mean(10.0 ** (power[stream_index][:, keep] / 10.0), axis=0))
    data_lines = [line for line in panel["lines"] if len(line[0]) == int(keep.sum())]
    assert len(data_lines) == 1
    np.testing.assert_allclose(data_lines[0][1], expected, rtol=0, atol=1e-12)
    np.testing.assert_allclose(data_lines[0][0], frequency[keep])
    # the four condition panels are drawn exactly as before (their own saved curves)
    for index in range(4):
        own = [line for line in axes[index]["lines"] if len(line[0]) == int(keep.sum())][0]
        np.testing.assert_allclose(own[1], power[stream_index, index, keep])
    # vertical lines of the all-conditions panel: 50 Hz mains and the 25 / 31.25 (/ 93.75) lines, nothing else
    verticals = sorted(float(line[0][0]) for line in panel["lines"] if len(line[0]) == 2 and line[0][0] == line[0][1])
    assert verticals == sorted((50.0,) + references)
    # the shared vertical scale is unchanged
    assert panel["ylim"] == axes[0]["ylim"]


def test_877_all_conditions_mean_is_linear_not_a_db_average(tmp_path: Path, monkeypatch):
    from eeg.reports.publication_figures import display_mean_psd_db

    db = np.array([[0.0, 10.0], [10.0, 10.0], [0.0, 10.0], [10.0, 10.0]]).T  # (frequencies, conditions)
    result = display_mean_psd_db(db)
    np.testing.assert_allclose(result, [10 * np.log10(5.5), 10.0])
    assert not np.allclose(result, db.mean(axis=-1))


def test_877_phase_figure_has_a_mean_arrow_per_board_labelled_as_a_display_average(tmp_path: Path, monkeypatch):
    authority = {"artifacts": _publication_artifacts(tmp_path)}
    facts, charts = _capture_figures(authority, monkeypatch)
    fact = facts["publication_cyton_daisy_phase"]
    phase = np.linspace(-0.2, 1.2, 16)
    legend = " | ".join(fact["legend"])
    assert "display average" in legend
    for name, board in (("Cyton", phase[:8]), ("Daisy", phase[8:])):
        vector = np.mean(np.exp(1j * board))
        degrees = np.degrees(np.angle(vector))
        entry = [text for text in fact["legend"] if "mean" in text and name in text]
        assert len(entry) == 1, fact["legend"]
        assert f"{degrees:.1f}°" in entry[0]
        assert f"{degrees / 360.0 * 20.0:.2f} ms" in entry[0]
    assert any("reference: 4 ms = 72° at 50 Hz" in text for text in fact["legend"])
    annotations = fact["axes"][0]["annotations"]
    arrows = [a for a in annotations if a.arrow_patch is not None]
    assert len(arrows) == 2
    for arrow, board in zip(sorted(arrows, key=lambda a: a.xy[0]), sorted((phase[:8], phase[8:]), key=lambda b: np.angle(np.mean(np.exp(1j * b))))):
        vector = np.mean(np.exp(1j * board))
        assert arrow.xy[0] == pytest.approx(np.angle(vector))
        assert arrow.xy[1] == pytest.approx(0.9)  # S877-1: fixed radius, direction only


def test_877_the_two_display_functions_return_the_arithmetic_means():
    from eeg.reports.publication_figures import display_mean_phase_vector

    angle, length = display_mean_phase_vector(np.array([0.1, 0.3]))
    assert angle == pytest.approx(0.2)
    assert length == pytest.approx(np.cos(0.1))


def test_877_morlet_title_denominator_follows_the_planned_run_count(tmp_path: Path, monkeypatch):
    artifacts = _publication_artifacts(tmp_path)
    path = artifacts["visualizations/morlet_power.v1.json"]["path"]
    descriptor = json.loads(path.read_text(encoding="utf-8"))

    def titles(counts, authority_extra):
        descriptor["averaged_epoch_count"] = {"wireless": counts, "sd": counts}
        path.write_text(json.dumps(descriptor), encoding="utf-8")
        facts, _ = _capture_figures({"artifacts": artifacts, **authority_extra}, monkeypatch)
        return [axis["title"] for axis in facts["publication_morlet_sd"]["axes"] if "Hz condition" in axis["title"]]

    # 24 Runs: byte-identical to the title printed before the change
    assert titles([575, 576, 576, 576], {"states": {"run_count": 24}})[0] == "72 Hz condition (575 of 576 epochs)"
    assert titles([575, 576, 576, 576], {})[0] == "72 Hz condition (575 of 576 epochs)"
    # 2 Runs: 24 epochs per Run per condition -> 48 is full, so no note; 47 is short of 48
    two = titles([48, 47, 48, 48], {"states": {"run_count": 2}})
    assert two[0] == "72 Hz condition" and two[1] == "80 Hz condition (47 of 48 epochs)"
