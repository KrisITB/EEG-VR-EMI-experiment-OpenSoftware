"""Deterministic, presentation-only SVG from saved report-model values."""

from __future__ import annotations

from html import escape
import json
import math
import re

import numpy as np

from eeg.contracts.canonical_json import canonical_json_bytes

from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .policies import (
    policy_artifact_name,
    report_policy,
)
from .formatting import nice_step
from .report_model import planned_run_count
from .saved_arrays import read_float64_npy, read_int16_npy

#: B follow-on: the saved contributing-Run count behind each heatmap slot.
HEATMAP_RUN_COUNT_KEY = "visualizations/epoch_frequency_heatmap_run_count.i16.npy"


def _available(field: dict) -> bool:
    return field.get("source_status") == "available_in_saved_source"


def _source_attribute(field: dict) -> str:
    if field.get("source_artifact_digest"):
        return f'data-source-digest="{escape(field["source_artifact_digest"], quote=True)}"'
    return f'data-source-file="{escape(field["source_artifact_key"], quote=True)}"'


def _policy_source(report_policy_id: str) -> dict:
    return {
        "source_artifact_key": policy_artifact_name(report_policy_id),
        "source_field_or_json_pointer": "/svg_policy",
    }


def symmetric_round_ticks(max_abs: float, *, per_side: int = 4) -> tuple[float, list[float]]:
    """pm574 B1/B6: an effect axis symmetric about 0, ticked at round values that include 0.

    Returns the half-width of the axis (a whole number of steps, at least ``max_abs``) and the
    ticks from minus to plus that half-width. Presentation only.
    """

    limit = max(float(max_abs), 1.0)
    step = nice_step(limit, per_side)
    count = int(math.ceil(limit / step - 1e-9))
    bound = count * step
    ticks = [round(step * index, 10) for index in range(-count, count + 1)]
    return bound, ticks


def _tick_text(value: float) -> str:
    text = f"{value:g}"
    return "0" if text in {"-0", "0"} else text.replace("-", "\u2212")


#: pm574 B1: the label under every panel of the primary-effect figures.
PRIMARY_EFFECT_AXIS_LABEL = "Effect: refresh on \u2212 safe rates, dB (power ratio)"


def build_primary_saved_estimate_charts(
    report_model: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> list[tuple[dict, str]]:
    """Render one spacious primary confidence-interval figure per recording path."""

    spec = report_policy(report_policy_id)["svg_policy"]
    primary_specs = spec.get("primary_figures") or {}
    section = next(
        (item for item in report_model["sections"] if item["section_id"] == spec["section_id"]),
        None,
    )
    if not section or not primary_specs:
        return []
    fields = list(section.get("fields") or [])
    estimate_pattern = re.compile(
        r"^primary\.(condition_(\d+)_h([123]))\.(sd|wireless)\.estimate_db$"
    )
    alias_pattern = re.compile(
        r"^components\.registry\.components\.(\d+)\.aliases_hz\.(sd|wireless)$"
    )
    # D-149: the Fp1/Fp2 effect of each test (saved six-family output), drawn beside the whole head.
    region_pattern = re.compile(
        r"^region\.fp1_fp2\.(condition_(\d+)_h([123]))\.(sd|wireless)\.estimate_db$"
    )
    components: dict[tuple[int, int], dict[str, dict]] = {}
    fp_components: dict[tuple[int, int], dict[str, dict]] = {}
    component_by_registry_index: dict[int, tuple[int, int]] = {}
    registry_values: dict[int, dict[str, object]] = {}
    for field in fields:
        field_id = str(field.get("field_id") or "")
        match = estimate_pattern.match(field_id)
        if match and _available(field):
            key = (int(match.group(2)), int(match.group(3)))
            components.setdefault(key, {})[match.group(4)] = field
            continue
        region_match = region_pattern.match(field_id)
        if region_match and _available(field):
            key = (int(region_match.group(2)), int(region_match.group(3)))
            fp_components.setdefault(key, {})[region_match.group(4)] = field
            continue
        registry_match = re.match(
            r"^components\.registry\.components\.(\d+)\.(active_condition_hz|harmonic)$",
            field_id,
        )
        if registry_match and _available(field):
            registry_values.setdefault(int(registry_match.group(1)), {})[
                registry_match.group(2)
            ] = field.get("saved_source_value")
    for registry_index, values in registry_values.items():
        if values.get("active_condition_hz") is not None and values.get("harmonic") is not None:
            component_by_registry_index[registry_index] = (
                int(values["active_condition_hz"]), int(values["harmonic"])
            )
    aliases: dict[tuple[int, int, str], dict] = {}
    for field in fields:
        match = alias_pattern.match(str(field.get("field_id") or ""))
        if match and _available(field) and int(match.group(1)) in component_by_registry_index:
            refresh, harmonic = component_by_registry_index[int(match.group(1))]
            aliases[(refresh, harmonic, match.group(2))] = field
    if not components:
        return []

    labels = {1: "Fundamental", 2: "Second harmonic", 3: "Third harmonic"}
    width, height = int(spec["width"]), int(spec.get("primary_height", spec["height"]))
    left, right = 190.0, width - 28.0
    top, bottom = 48.0, height - 12.0  # pm574 B1: the axis label now sits inside each panel
    panel_gap = 18.0
    panel_height = (bottom - top - 2 * panel_gap) / 3.0
    results: list[tuple[dict, str]] = []
    for pathway in ("sd", "wireless"):
        path_fields = [value[pathway] for value in components.values() if pathway in value]
        fp_fields = [value[pathway] for value in fp_components.values() if pathway in value]
        ci_fields = []
        for estimate in [*path_fields, *fp_fields]:
            ci_id = str(estimate["field_id"]).replace("estimate_db", "confidence_interval_95_db")
            ci = next((field for field in fields if field.get("field_id") == ci_id), None)
            if ci:
                ci_fields.append(ci)
        finite = [
            abs(float(value))
            for field in [*path_fields, *fp_fields, *ci_fields]
            for value in (
                field.get("saved_source_value")
                if isinstance(field.get("saved_source_value"), list)
                else [field.get("saved_source_value")]
            )
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        ]
        bound, axis_ticks = symmetric_round_ticks(max(2.0, max(finite or [1.0])))
        low, high = -bound, bound
        path_spec = primary_specs[pathway]
        data = [*path_fields, *fp_fields, *ci_fields, *[field for key, field in aliases.items() if key[2] == pathway]]
        chart_model = {
            "chart_id": path_spec["chart_id"],
            "status": "rendered_from_saved_values",
            "chart_specification_id": spec["policy_id"],
            "pathway": pathway,
            "display_domain_db": [low, high],
            "data": data,
            "policy_source": _policy_source(report_policy_id),
        }
        chart_identity = f"{report_model['report_id']}:{chart_model['chart_id']}"

        def x_coordinate(value: float) -> float:
            return left + (value - low) / (high - low) * (right - left)

        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="{chart_model["chart_id"]}-title">',
            f'<title id="{chart_model["chart_id"]}-title">{escape(path_spec["caption"]["title"])}</title>',
            f'<metadata data-chart-identity="{chart_identity}">{escape(canonical_json_bytes(chart_model).decode("utf-8"))}</metadata>',
            f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        ]
        for datum in data:
            lines.append(
                f'<g data-source-field="{escape(datum["source_field_or_json_pointer"], quote=True)}" {_source_attribute(datum)}></g>'
            )
        # pm574 B1: which unit each interval used (8 Runs or the pair means), from the saved basis.
        basis_by_ci = {
            str(field.get("field_id")): str(field["interval_basis"])
            for field in ci_fields
            if field.get("interval_basis")
        }
        pair_bases = sorted({text for text in basis_by_ci.values() if "pair means" in text})
        run_bases = sorted({text for text in basis_by_ci.values() if "pair means" not in text})
        # D-149: with Fp1/Fp2 points, each refresh-rate row holds two points on their own
        # vertical offsets (more than two marker radii apart), so neither hides the other.
        two_regions = bool(fp_fields)
        region_offset = 6.5 if two_regions else 0.0
        fp_colour = "#b45309"
        if two_regions:
            legend_y = 30.0
            lines.extend([
                f'<line x1="{left:.2f}" y1="{legend_y:.2f}" x2="{left + 22:.2f}" y2="{legend_y:.2f}" stroke="#2357a7" stroke-width="2"/>',
                f'<circle cx="{left + 11:.2f}" cy="{legend_y:.2f}" r="4.8" fill="#2357a7"/>',
                f'<text x="{left + 30:.2f}" y="{legend_y + 4:.2f}" font-family="system-ui, sans-serif" font-size="11">whole head (16 channels)</text>',
                f'<line x1="{left + 200:.2f}" y1="{legend_y:.2f}" x2="{left + 222:.2f}" y2="{legend_y:.2f}" stroke="{fp_colour}" stroke-width="2"/>',
                f'<circle cx="{left + 211:.2f}" cy="{legend_y:.2f}" r="4.8" fill="#ffffff" stroke="{fp_colour}" stroke-width="2"/>',
                f'<text x="{left + 230:.2f}" y="{legend_y + 4:.2f}" font-family="system-ui, sans-serif" font-size="11">Fp1 and Fp2</text>',
            ])
        if pair_bases or run_bases:
            legend_y2 = 14.0
            legend_x = left + 0.0
            lines.extend([
                *([
                    f'<circle cx="{legend_x:.2f}" cy="{legend_y2:.2f}" r="4.2" fill="#64748b"/>',
                    f'<text x="{legend_x + 9:.2f}" y="{legend_y2 + 4:.2f}" font-family="system-ui, sans-serif" font-size="10" data-basis-legend="runs">{escape(run_bases[0])}</text>',
                ] if run_bases else []),
                *([
                    f'<rect x="{legend_x + 150:.2f}" y="{legend_y2 - 4.2:.2f}" width="8.4" height="8.4" fill="#64748b"/>',
                    f'<text x="{legend_x + 163:.2f}" y="{legend_y2 + 4:.2f}" font-family="system-ui, sans-serif" font-size="10" data-basis-legend="pairs">{escape(pair_bases[0])}</text>',
                ] if pair_bases else []),
            ])
        axis_band = 42.0  # pm574 B1: ticks, tick labels and the axis label under each panel
        for harmonic in (1, 2, 3):
            panel_top = top + (harmonic - 1) * (panel_height + panel_gap)
            panel_bottom = panel_top + panel_height
            axis_y = panel_bottom - axis_band
            lines.extend([
                f'<rect x="8" y="{panel_top:.2f}" width="{right - 8:.2f}" height="{panel_height:.2f}" rx="5" fill="#ffffff" stroke="#cbd5e1"/>',
                f'<text x="18" y="{panel_top + 19:.2f}" font-family="system-ui, sans-serif" font-size="13" font-weight="700">{labels[harmonic]}</text>',
            ])
            # pm574 B1: light gridlines at every round tick, then the zero reference over them.
            for tick in axis_ticks:
                x = x_coordinate(float(tick))
                lines.append(f'<line x1="{x:.2f}" y1="{panel_top + 27:.2f}" x2="{x:.2f}" y2="{axis_y:.2f}" stroke="#e2e8f0" stroke-width="0.8" data-gridline="true"/>')
            zero_x = x_coordinate(0.0)
            lines.append(f'<line x1="{zero_x:.2f}" y1="{panel_top + 27:.2f}" x2="{zero_x:.2f}" y2="{axis_y:.2f}" stroke="#334155" stroke-width="1.1" data-zero-reference="true"/>')
            lines.append(f'<line x1="{left:.2f}" y1="{axis_y:.2f}" x2="{right:.2f}" y2="{axis_y:.2f}" stroke="#64748b" stroke-width="0.8"/>')
            for tick in axis_ticks:
                x = x_coordinate(float(tick))
                lines.append(f'<line x1="{x:.2f}" y1="{axis_y:.2f}" x2="{x:.2f}" y2="{axis_y + 4:.2f}" stroke="#64748b"/><text x="{x:.2f}" y="{axis_y + 15:.2f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="9" data-axis-tick="{tick:g}">{_tick_text(float(tick))}</text>')
            lines.append(f'<text x="{(left + right) / 2:.2f}" y="{axis_y + 31:.2f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10" data-axis-label="effect">{escape(PRIMARY_EFFECT_AXIS_LABEL)}</text>')
            row_area_top = panel_top + 35.0
            row_area_bottom = axis_y - 5.0
            for row_index, refresh in enumerate((72, 80, 90, 120)):
                y = row_area_top + (row_index + 0.5) * (row_area_bottom - row_area_top) / 4.0
                estimate = components.get((refresh, harmonic), {}).get(pathway)
                fp_estimate = fp_components.get((refresh, harmonic), {}).get(pathway)
                if not estimate and not fp_estimate:
                    continue
                alias = aliases.get((refresh, harmonic, pathway), {}).get("saved_source_value")
                alias_text = f" → {float(alias):g} Hz" if isinstance(alias, (int, float)) else ""
                lines.append(f'<text x="{left - 11:.2f}" y="{y + 3.5:.2f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="10">{refresh} Hz{alias_text}</text>')
                for point, point_y, colour, region in (
                    (estimate, y - region_offset, "#2357a7", "whole head"),
                    (fp_estimate, y + region_offset, fp_colour, "Fp1 and Fp2"),
                ):
                    if not point:
                        continue
                    value = float(point["saved_source_value"])
                    ci_id = str(point["field_id"]).replace("estimate_db", "confidence_interval_95_db")
                    ci_field = next((field for field in ci_fields if field.get("field_id") == ci_id), None)
                    ci = (ci_field or {}).get("saved_source_value")
                    cap = 3.0 if two_regions else 4.0
                    if isinstance(ci, list) and len(ci) == 2:
                        ci_low, ci_high = x_coordinate(float(ci[0])), x_coordinate(float(ci[1]))
                        lines.append(f'<line x1="{ci_low:.2f}" y1="{point_y:.2f}" x2="{ci_high:.2f}" y2="{point_y:.2f}" stroke="{colour}" stroke-width="2"/><line x1="{ci_low:.2f}" y1="{point_y - cap:g}" x2="{ci_low:.2f}" y2="{point_y + cap:g}" stroke="{colour}"/><line x1="{ci_high:.2f}" y1="{point_y - cap:g}" x2="{ci_high:.2f}" y2="{point_y + cap:g}" stroke="{colour}"/>'
                                     if two_regions else
                                     f'<line x1="{ci_low:.2f}" y1="{y:.2f}" x2="{ci_high:.2f}" y2="{y:.2f}" stroke="#2357a7" stroke-width="2"/><line x1="{ci_low:.2f}" y1="{y - 4:.2f}" x2="{ci_low:.2f}" y2="{y + 4:.2f}" stroke="#2357a7"/><line x1="{ci_high:.2f}" y1="{y - 4:.2f}" x2="{ci_high:.2f}" y2="{y + 4:.2f}" stroke="#2357a7"/>')
                    basis = basis_by_ci.get(ci_id, "")
                    basis_attribute = f' data-interval-basis="{escape(basis, quote=True)}"' if basis else ""
                    cx = x_coordinate(value)
                    cy = y if not two_regions else point_y
                    if not two_regions:
                        fill, stroke = "#2357a7", ""
                        region_attribute = ""
                    elif region == "whole head":
                        fill, stroke = colour, ""
                        region_attribute = f' data-region="{region}"'
                    else:
                        fill, stroke = "#ffffff", f' stroke="{colour}" stroke-width="2"'
                        region_attribute = f' data-region="{region}"'
                    if "pair means" in basis:
                        # pm574 B1: a square marks a point whose interval is from the pair means.
                        lines.append(f'<rect x="{cx - 4.4:.2f}" y="{cy - 4.4:.2f}" width="8.8" height="8.8" fill="{fill}"{stroke} data-stream="{pathway}"{region_attribute}{basis_attribute}/>')
                    else:
                        lines.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="4.8" fill="{fill}"{stroke} data-stream="{pathway}"{region_attribute}{basis_attribute}/>')
        lines.append('</svg>')
        results.append(({**chart_model, "chart_identity": chart_identity}, "\n".join(lines) + "\n"))
    return results


def build_primary_saved_estimate_chart(
    report_model: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> tuple[dict | None, str | None]:
    """Compatibility wrapper returning the first path-specific v7 chart."""

    charts = build_primary_saved_estimate_charts(report_model, report_policy_id)
    return charts[0] if charts else (None, None)


def round_axis_ticks(limit: float) -> list[float]:
    """Round tick positions (0, 10, 20, ... or 0, 25, 50, ...) from 0 up to ``limit``."""

    step = 25.0 if limit > 100.0 else 10.0
    count = int(limit // step)
    return [step * index for index in range(count + 1)]


def build_target_control_coordinate_charts(
    report_model: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> list[tuple[dict, str]]:
    """Render pathway-specific linear coordinates from the saved registry."""

    svg_policy = report_policy(report_policy_id)["svg_policy"]
    coordinate_policy = svg_policy.get("coordinate_maps")
    if not isinstance(coordinate_policy, dict):
        return []
    fields = []
    for section in report_model["sections"]:
        if section["section_id"] == coordinate_policy["section_id"]:
            fields = list(section["fields"])
            break
    pattern = re.compile(
        r"^components\.registry\.components\.(\d+)\."
        r"(component_id|active_condition_hz|harmonic|physical_frequency_hz|"
        r"aliases_hz\.(?:wireless|sd))$"
    )
    components: dict[int, dict[str, dict]] = {}
    used_fields = []
    for field in fields:
        match = pattern.match(str(field.get("field_id") or ""))
        if not match or not _available(field):
            continue
        components.setdefault(int(match.group(1)), {})[match.group(2)] = field
        used_fields.append(field)
    if not components:
        return []

    normalized: list[dict] = []
    for index, values in sorted(components.items()):
        active = values.get("active_condition_hz")
        harmonic = values.get("harmonic")
        if not active or not harmonic:
            continue
        normalized.append({
            "index": index,
            "values": values,
            "active_condition_hz": float(active["saved_source_value"]),
            "harmonic": int(harmonic["saved_source_value"]),
        })
    results = []
    width, height = svg_policy["width"], svg_policy["height"]
    harmonic_colors = {1: "#2563eb", 2: "#0f766e", 3: "#b45309"}
    ordered_rows = sorted(
        normalized, key=lambda row: (row["active_condition_hz"], row["harmonic"])
    )
    for pathway in ("wireless", "sd"):
        spec = coordinate_policy[pathway]
        nyquist = float(spec["nyquist_hz"])
        chart_data = [
            field for field in used_fields
            if ".aliases_hz." not in field["field_id"]
            or field["field_id"].endswith("." + pathway)
        ]
        chart_model = {
            "chart_id": spec["chart_id"],
            "status": "rendered_from_saved_values",
            "chart_specification_id": coordinate_policy["policy_id"],
            "pathway_nyquist_hz": nyquist,
            "target_symbol": "filled_circle",
            "data": chart_data,
            "policy_source": _policy_source(report_policy_id),
        }
        chart_identity = f"{report_model['report_id']}:{chart_model['chart_id']}"
        left, right, top, bottom = 222.0, width - 22.0, 54.0, height - 35.0
        row_step = (bottom - top) / len(ordered_rows)

        def x_coordinate(frequency: float) -> float:
            return left + frequency / nyquist * (right - left)

        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="{svg_policy["view_box"]}" role="img" aria-labelledby="{spec["chart_id"]}-title">',
            f'<title id="{spec["chart_id"]}-title">{escape(spec["title"])}</title>',
            f'<metadata data-chart-identity="{chart_identity}">{escape(canonical_json_bytes(chart_model).decode("utf-8"))}</metadata>',
            f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
            f'<text x="{left:.3f}" y="22" font-family="system-ui, sans-serif" font-size="15" font-weight="700">{escape(spec["title"])}</text>',
            f'<line x1="{left:.3f}" y1="{top - 8:.3f}" x2="{right:.3f}" y2="{top - 8:.3f}" stroke="#172033"/>',
            f'<text x="{right:.3f}" y="{top - 14:.3f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="10">Nyquist {nyquist:g} Hz</text>',
        ]
        for datum in chart_data:
            lines.append(f'<g data-source-field="{escape(datum["source_field_or_json_pointer"], quote=True)}" {_source_attribute(datum)}></g>')
        for frequency in round_axis_ticks(nyquist):
            x = x_coordinate(frequency)
            lines.append(f'<line x1="{x:.3f}" y1="{top - 8:.3f}" x2="{x:.3f}" y2="{bottom:.3f}" stroke="#e2e8f0"/>')
            lines.append(f'<text x="{x:.3f}" y="{height - 20:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="9">{frequency:g}</text>')
        for index, row in enumerate(ordered_rows):
            y = top + (index + 0.5) * row_step
            # one colour per harmonic (all fundamentals alike, all 2nd harmonics alike...).
            color = harmonic_colors.get(row["harmonic"], "#334155")
            alias_field = row["values"].get(f"aliases_hz.{pathway}")
            physical_field = row["values"].get("physical_frequency_hz")
            if (
                alias_field is None
                or physical_field is None
                or alias_field.get("saved_source_value") is None
                or physical_field.get("saved_source_value") is None
            ):
                continue
            target = float(alias_field["saved_source_value"])
            physical = float(physical_field["saved_source_value"])
            target_x = x_coordinate(target)
            order = {1: "Fundamental", 2: "Second harmonic", 3: "Third harmonic"}.get(
                row["harmonic"], f"Harmonic {row['harmonic']}"
            )
            label = (
                f"{row['active_condition_hz']:g} Hz · {order} · "
                f"{physical:g} → {target:g} Hz"
            )
            lines.append(f'<text x="{left - 9:.3f}" y="{y + 3.5:.3f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="9">{escape(label)}</text>')
            lines.append(f'<circle cx="{target_x:.3f}" cy="{y:.3f}" r="5.5" fill="{color}" stroke="#ffffff" stroke-width="1.5" data-symbol="target"/>')
        lines.extend([
            f'<text x="{(left + right) / 2:.3f}" y="{height - 1:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10">Recorded frequency (Hz); colour = harmonic</text>',
            '</svg>',
        ])
        results.append(({**chart_model, "chart_identity": chart_identity}, "\n".join(lines) + "\n"))
    return results

def _heatmap_color(value: float, low: float, high: float) -> str:
    normalized = max(0.0, min(1.0, (value - low) / (high - low)))
    stops = (
        (8, 14, 44),
        (30, 64, 175),
        (8, 145, 178),
        (34, 197, 94),
        (250, 204, 21),
        (239, 68, 68),
    )
    position = normalized * (len(stops) - 1)
    index = min(len(stops) - 2, int(position))
    fraction = position - index
    left, right = stops[index], stops[index + 1]
    rgb = tuple(
        round(left[channel] + (right[channel] - left[channel]) * fraction)
        for channel in range(3)
    )
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def heatmap_slot_run_counts(
    stream_counts: list, values: list, frequency_count: int
) -> list:
    """Per epoch slot, the Runs behind the drawn cells (None when nothing is drawn).

    The count is the smallest over the slot's drawn (finite) frequency cells, so a slot
    that averages 23 Runs is never shown as 24.
    """

    result = []
    for slot in range(96):
        drawn = [
            int(stream_counts[slot][index])
            for index in range(frequency_count)
            if isinstance(values[slot][index], (int, float))
            and math.isfinite(float(values[slot][index]))
        ]
        result.append(min(drawn) if drawn else None)
    return result


HEATMAP_RUN_COUNT_FIELD_ID = "visualization.epoch_frequency_heatmap.contributing_run_count"


def _heatmap_run_count_trace(
    slot_run_counts: list | None, artifact: dict | None, key: str, planned: int
) -> list[dict]:
    """The per-slot contributing-Run counts as one traced chart datum (none if not saved).

    Value: per epoch position, the smallest saved count over the drawn cells (None where
    nothing is drawn), read from the saved run-count array; the chart's n labels show it.
    """

    if slot_run_counts is None or not artifact:
        return []
    reduced = [
        f"position {slot + 1}: n={count}"
        for slot, count in enumerate(slot_run_counts)
        if count is not None and count < planned
    ]
    return [
        {
            "field_id": HEATMAP_RUN_COUNT_FIELD_ID,
            "saved_source_value": list(slot_run_counts),
            "display_formatted_value": "; ".join(reduced)
            if reduced
            else f"all drawn positions: n={planned}",
            "source_artifact_key": artifact.get("source_file", key),
            "source_field_or_json_pointer": "/",
            "source_status": artifact.get("source_status", "available_in_saved_source"),
        }
    ]


def heatmap_chart_slot_run_counts(chart_model: dict) -> list | None:
    """The traced per-slot counts of a rendered heatmap chart model (None if not saved)."""

    for datum in chart_model.get("data", []):
        if datum.get("field_id") == HEATMAP_RUN_COUNT_FIELD_ID:
            return datum["saved_source_value"]
    return None


def build_epoch_frequency_heatmap_charts(
    authority: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> list[tuple[dict, str]]:
    """Color-map a saved render-ready epoch/frequency analysis artifact."""

    svg_policy = report_policy(report_policy_id)["svg_policy"]
    heatmap_policy = svg_policy.get("epoch_frequency_heatmaps")
    if not isinstance(heatmap_policy, dict):
        return []
    descriptor_key = heatmap_policy["source_descriptor"]
    array_key = heatmap_policy["source_array"]
    descriptor_artifact = authority.get("artifacts", {}).get(descriptor_key)
    array_artifact = authority.get("artifacts", {}).get(array_key)
    if not descriptor_artifact and not array_artifact:
        return []
    if not descriptor_artifact or not array_artifact:
        raise ReportError(
            "source_artifact_mismatch",
            "Epoch-frequency heatmap descriptor and array must be saved together",
        )
    try:
        descriptor = json.loads(
            descriptor_artifact["path"].read_text(encoding="utf-8")
        )
        array = read_float64_npy(array_artifact["path"])
    except (OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
        raise ReportError(
            "source_artifact_mismatch",
            "Epoch-frequency heatmap source artifact is invalid",
        ) from exc
    if (
        descriptor.get("schema_version")
        != "experiment1_epoch_frequency_heatmap.v1"
        or descriptor.get("stream_order") != ["sd", "wireless"]
        or descriptor.get("epoch_position_count") != 96
        or descriptor.get("frequency_center_count") != 66
        or array.get("dtype") != "<f8"
        or array.get("shape") != [2, 96, 66]
    ):
        raise ReportError(
            "source_artifact_mismatch",
            "Epoch-frequency heatmap source violates its render-ready contract",
        )
    # B follow-on: a slot where a Run lost its SD epoch averages the Runs that have
    # it; the saved count is shown on the chart (n=23). Older saved analyses without the
    # count artifact render as before, with no count shown.
    run_count_key = heatmap_policy.get("source_run_count", HEATMAP_RUN_COUNT_KEY)
    run_count_artifact = authority.get("artifacts", {}).get(run_count_key)
    run_counts = None
    if run_count_artifact:
        try:
            run_counts = read_int16_npy(run_count_artifact["path"])
        except (OSError, ValueError, KeyError) as exc:
            raise ReportError(
                "source_artifact_mismatch",
                "Epoch-frequency heatmap run-count artifact is invalid",
            ) from exc
        if run_counts.get("shape") != [2, 96, 66]:
            raise ReportError(
                "source_artifact_mismatch",
                "Epoch-frequency heatmap run-count artifact violates its contract",
            )

    traces = [
        {
            "field_id": "visualization.epoch_frequency_heatmap.descriptor",
            "saved_source_value": {
                "schema_version": descriptor.get("schema_version"),
                "stream_order": descriptor.get("stream_order"),
                "epoch_position_count": descriptor.get("epoch_position_count"),
                "frequency_center_count": descriptor.get("frequency_center_count"),
            },
            "display_formatted_value": "saved render-ready heatmap descriptor",
            "source_artifact_key": descriptor_artifact.get("source_file", descriptor_key),
            "source_field_or_json_pointer": "/",
            "source_artifact_digest": descriptor_artifact.get("byte_sha256"),
            "source_status": descriptor_artifact.get("source_status", "available_in_saved_source"),
        },
        {
            "field_id": "visualization.epoch_frequency_heatmap.power_db",
            "saved_source_value": {"dtype": "<f8", "shape": [2, 96, 66]},
            "display_formatted_value": "2 streams x 96 epoch positions x 66 frequency centers",
            "source_artifact_key": array_artifact.get("source_file", array_key),
            "source_field_or_json_pointer": "/",
            "source_artifact_digest": array_artifact.get("byte_sha256"),
            "source_status": array_artifact.get("source_status", "available_in_saved_source"),
        },
    ]
    for trace in traces:
        trace.pop("source_artifact_digest", None)
    planned = planned_run_count(authority)
    width, height = svg_policy["width"], svg_policy["height"]
    left, right, top, bottom = 58.0, width - 82.0, 38.0, height - 46.0
    cell_width = (right - left) / 96.0
    results = []
    for pathway in ("wireless", "sd"):
        spec = heatmap_policy[pathway]
        stream_index = int(spec["stream_index"])
        maximum_frequency = 62.5 if pathway == "wireless" else 65.0
        frequency_count = 63 if pathway == "wireless" else 66
        values = [row[:frequency_count] for row in array["values"][stream_index]]
        slot_run_counts = (
            heatmap_slot_run_counts(
                run_counts["values"][stream_index], values, frequency_count
            )
            if run_counts is not None
            else None
        )
        cell_height = (bottom - top) / frequency_count
        finite = np.asarray(values, dtype=float)
        finite = finite[np.isfinite(finite)]
        if finite.size == 0:
            low, high = -3.0, 3.0
            q02, q98 = math.nan, math.nan
        else:
            q02, q98 = [float(value) for value in np.quantile(finite, [0.02, 0.98])]
            low, high = q02, q98
            if high - low < 6.0:
                midpoint = (low + high) / 2.0
                low, high = midpoint - 3.0, midpoint + 3.0
            padding = 0.05 * (high - low)
            low = float(math.floor(low - padding))
            high = float(math.ceil(high + padding))
        chart_model = {
            "chart_id": spec["chart_id"],
            "status": "rendered_from_saved_values",
            "chart_specification_id": heatmap_policy["policy_id"],
            "display_domain_db": [low, high],
            "display_scaling": heatmap_policy.get(
                "display_scaling",
                "finite_q02_q98_minimum_6db_pad_5pct_round_outward_1db_per_stream",
            ),
            "display_quantiles_db": [q02, q98],
            "display_frequency_domain_hz": [0.0, maximum_frequency],
            "data": traces + _heatmap_run_count_trace(
                slot_run_counts, run_count_artifact, run_count_key, planned
            ),
            "policy_source": _policy_source(report_policy_id),
        }
        chart_identity = f"{authority['manifest']['analysis_id']}:{chart_model['chart_id']}"
        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="{svg_policy["view_box"]}" role="img" aria-labelledby="{spec["chart_id"]}-title">',
            f'<title id="{spec["chart_id"]}-title">{escape(spec["title"])}</title>',
            f'<metadata data-chart-identity="{chart_identity}" data-display-low-db="{low:g}" data-display-high-db="{high:g}" data-q02-db="{q02:g}" data-q98-db="{q98:g}">{escape(canonical_json_bytes(chart_model).decode("utf-8"))}</metadata>',
            f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
            f'<text x="{left:.3f}" y="20" font-family="system-ui, sans-serif" font-size="14" font-weight="700" fill="#172033">{escape(spec["title"])}</text>',
        ]
        # Every chart datum, the saved Run counts included, carries its source group.
        for datum in chart_model["data"]:
            lines.append(
                f'<g data-source-field="{escape(datum["source_field_or_json_pointer"], quote=True)}" '
                f'{_source_attribute(datum)}></g>'
            )
        for epoch_index in range(96):
            for frequency_index in range(frequency_count):
                raw = values[epoch_index][frequency_index]
                fill = (
                    _heatmap_color(float(raw), low, high)
                    if isinstance(raw, (int, float)) and math.isfinite(float(raw))
                    else heatmap_policy["unavailable_fill"]
                )
                x = left + epoch_index * cell_width
                y = bottom - (frequency_index + 1) * cell_height
                lines.append(
                    f'<rect x="{x:.3f}" y="{y:.3f}" width="{cell_width + 0.02:.3f}" height="{cell_height + 0.02:.3f}" fill="{fill}"/>'
                )
        reduced = [
            (slot, count)
            for slot, count in enumerate(slot_run_counts or [])
            if count is not None and count < planned
        ]
        for slot, count in reduced:
            # The slot averages fewer than the planned number of Runs (B follow-on): mark it with n.
            x = left + (slot + 0.5) * cell_width
            lines.append(
                f'<text x="{x:.3f}" y="{top - 3:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="7" fill="#334155" data-slot-run-count="{count}">n={count}</text>'
            )
        if reduced:
            listing = ", ".join(f"position {slot + 1}: n={count}" for slot, count in reduced)
            # leaves slices out of the SD card only; on the live stream a reduced
            # count (not expected in practice) is shown without that reason.
            reason = (
                f"SD card, fewer than {planned} Runs (a Run's not-evaluable SD epoch left out): "
                if pathway == "sd"
                else f"Live stream, fewer than {planned} Runs: "
            )
            lines.append(
                f'<text x="{left:.3f}" y="{height - 18:.3f}" font-family="system-ui, sans-serif" font-size="8" fill="#334155" data-reduced-run-count="true">'
                f'{escape(reason + listing)}</text>'
            )
        lines.extend([
            f'<line x1="{left:.3f}" y1="{bottom:.3f}" x2="{right:.3f}" y2="{bottom:.3f}" stroke="#475569"/>',
            f'<line x1="{left:.3f}" y1="{top:.3f}" x2="{left:.3f}" y2="{bottom:.3f}" stroke="#475569"/>',
        ])
        for frequency in range(0, int(maximum_frequency) + 1, 10):
            y = bottom - (frequency / maximum_frequency) * (bottom - top)
            lines.append(f'<line x1="{left - 4:.3f}" y1="{y:.3f}" x2="{left:.3f}" y2="{y:.3f}" stroke="#475569"/>')
            lines.append(f'<text x="{left - 8:.3f}" y="{y + 3:.3f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="9" fill="#475569">{frequency}</text>')
        lines.append(f'<text x="{left - 8:.3f}" y="{top + 3:.3f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="9" fill="#475569">{maximum_frequency:g}</text>')
        for epoch in (1, 24, 48, 72, 96):
            x = left + (epoch - 0.5) * cell_width
            lines.append(f'<line x1="{x:.3f}" y1="{bottom:.3f}" x2="{x:.3f}" y2="{bottom + 4:.3f}" stroke="#475569"/>')
            lines.append(f'<text x="{x:.3f}" y="{bottom + 16:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="9" fill="#475569">{epoch}</text>')
        lines.extend([
            f'<text x="{(left + right) / 2:.3f}" y="{height - 5:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10" fill="#475569">Within-Run epoch position</text>',
            f'<text x="12" y="{(top + bottom) / 2:.3f}" transform="rotate(-90 12 {(top + bottom) / 2:.3f})" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10" fill="#475569">Frequency (Hz)</text>',
            f'<text x="{right:.3f}" y="20" text-anchor="end" font-family="system-ui, sans-serif" font-size="9" fill="#64748b">display {low:g} to {high:g} dB re 1 µV²/Hz</text>',
        ])
        color_x = right + 22.0
        color_width = 16.0
        color_steps = 48
        for color_index in range(color_steps):
            fraction = color_index / (color_steps - 1)
            value = low + fraction * (high - low)
            y = bottom - (color_index + 1) * (bottom - top) / color_steps
            lines.append(f'<rect x="{color_x:.3f}" y="{y:.3f}" width="{color_width:.3f}" height="{(bottom - top) / color_steps + .05:.3f}" fill="{_heatmap_color(value, low, high)}"/>')
        lines.extend([
            f'<text x="{color_x + color_width + 6:.3f}" y="{top + 4:.3f}" font-family="system-ui, sans-serif" font-size="9">{high:g}</text>',
            f'<text x="{color_x + color_width + 6:.3f}" y="{bottom:.3f}" font-family="system-ui, sans-serif" font-size="9">{low:g}</text>',
            f'<text x="{width - 5:.3f}" y="{(top + bottom) / 2:.3f}" transform="rotate(-90 {width - 5:.3f} {(top + bottom) / 2:.3f})" text-anchor="middle" font-family="system-ui, sans-serif" font-size="9">PSD (dB re 1 µV²/Hz)</text>',
            '<g data-color-bar="true"/>',
            '</svg>',
        ])
        results.append(
            (
                {**chart_model, "chart_identity": chart_identity},
                "\n".join(lines) + "\n",
            )
        )
    return results
