"""Deterministic SVG for saved, descriptive mains-frequency plot data."""

from __future__ import annotations

from html import escape
import math

from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .formatting import nice_step
from .policies import policy_artifact_name, report_policy


PLOT_SCHEMA = "mains_frequency_retained_epoch_plot_data.v1"


#: Most tick labels a Run axis carries before it labels every k-th Run (a legibility limit, not a Run count).
MAX_RUN_TICKS = 24


def run_axis_ticks(run_count: int) -> list[int]:
    """Tick positions for a Run axis 1..``run_count``: every Run up to MAX_RUN_TICKS, else an even step.

    pm574 B4/B5: every Run is labelled (1, 2, ..., 8 at 8 Runs; all 24 at 24), so no Run on the
    mains and Run-by-Run axes is left without its number.
    """

    step = max(1, -(-int(run_count) // MAX_RUN_TICKS))
    return list(range(1, int(run_count) + 1))[::step]


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _read_plot_data(authority: dict) -> tuple[dict, dict] | None:
    key = "descriptive/mains_frequency_context.v1.json"
    artifact = authority.get("artifacts", {}).get(key)
    if not artifact:
        return None
    try:
        import json

        context = json.loads(artifact["path"].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise ReportError(
            "source_artifact_mismatch",
            "Invalid saved mains-frequency context",
        ) from exc
    plot_data = context.get("plot_data")
    if plot_data is None:
        return None
    if not isinstance(plot_data, dict):
        raise ReportError(
            "source_artifact_mismatch",
            "Saved mains-frequency plot data is invalid",
        )
    return plot_data, artifact


def _validated_plot_data(value: dict) -> tuple[list[dict], int, float, float, float]:
    observations = value.get("observations")
    runs = value.get("runs")
    domain = value.get("display_domain_hz")
    run_count = value.get("accepted_run_count")
    nominal = value.get("nominal_reference_hz")
    if (
        value.get("schema_version") != PLOT_SCHEMA
        or value.get("missing_value_semantics")
        != "gap_not_zero_and_no_nominal_fallback"
        or not isinstance(observations, list)
        or not isinstance(runs, list)
        or not isinstance(run_count, int)
        or isinstance(run_count, bool)
        or run_count < 1
        or len(runs) != run_count
        or not isinstance(domain, list)
        or len(domain) != 2
        or not all(_finite_number(item) for item in domain)
        or float(domain[0]) >= float(domain[1])
        or not _finite_number(nominal)
        or not float(domain[0]) <= float(nominal) <= float(domain[1])
    ):
        raise ReportError(
            "source_artifact_mismatch",
            "Saved mains-frequency plot data contract failed",
        )
    checked = []
    for item in observations:
        median = item.get("locked_epoch_median_hz") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("accepted_run_position"), int)
            or isinstance(item.get("accepted_run_position"), bool)
            or not 1 <= item["accepted_run_position"] <= run_count
            or not isinstance(item.get("retained_epoch_position"), int)
            or isinstance(item.get("retained_epoch_position"), bool)
            or item["retained_epoch_position"] < 1
            or not _finite_number(item.get("plot_position"))
            or not (
                median is None
                or (
                    _finite_number(median)
                    and float(domain[0]) <= float(median) <= float(domain[1])
                )
            )
        ):
            raise ReportError(
                "source_artifact_mismatch",
                "Saved mains-frequency plot observation contract failed",
            )
        checked.append(item)
    return checked, run_count, float(domain[0]), float(domain[1]), float(nominal)


def _marker(item: dict, x: float, y: float) -> str:
    refresh = item.get("refresh_hz")
    attributes = (
        f'data-run-position="{item["accepted_run_position"]}" '
        f'data-retained-epoch="{item["retained_epoch_position"]}" '
        f'data-refresh-hz="{escape(str(refresh), quote=True)}" '
        f'data-mains-frequency-hz="{float(item["locked_epoch_median_hz"]):.12g}"'
    )
    if refresh == 72:
        return f'<circle cx="{x:.3f}" cy="{y:.3f}" r="2.300" fill="#2563eb" {attributes}/>'
    if refresh == 80:
        return f'<rect x="{x - 2.1:.3f}" y="{y - 2.1:.3f}" width="4.200" height="4.200" fill="#15803d" {attributes}/>'
    if refresh == 90:
        points = f"{x:.3f},{y - 2.6:.3f} {x - 2.4:.3f},{y + 2.0:.3f} {x + 2.4:.3f},{y + 2.0:.3f}"
        return f'<polygon points="{points}" fill="#b45309" {attributes}/>'
    if refresh == 120:
        points = f"{x:.3f},{y - 2.7:.3f} {x - 2.7:.3f},{y:.3f} {x:.3f},{y + 2.7:.3f} {x + 2.7:.3f},{y:.3f}"
        return f'<polygon points="{points}" fill="#7c3aed" {attributes}/>'
    return (
        f'<path d="M {x - 2.2:.3f} {y - 2.2:.3f} L {x + 2.2:.3f} {y + 2.2:.3f} '
        f'M {x - 2.2:.3f} {y + 2.2:.3f} L {x + 2.2:.3f} {y - 2.2:.3f}" '
        f'stroke="#475569" fill="none" {attributes}/>'
    )


def build_mains_frequency_chart(
    authority: dict,
    report_id: str,
) -> tuple[dict | None, str | None]:
    """Map saved plot-ready values to SVG without scientific calculation."""

    resolved = _read_plot_data(authority)
    if resolved is None:
        return None, None
    plot_data, artifact = resolved
    observations, run_count, low, high, nominal = _validated_plot_data(plot_data)
    policy = report_policy(ORDINARY_REPORT_POLICY_ID)
    spec = policy["svg_policy"]["mains_frequency_context"]
    width, height = policy["svg_policy"]["width"], policy["svg_policy"]["height"]
    chart_id = spec["chart_id"]
    trace = {
        "field_id": "mains_frequency.plot_data",
        "saved_source_value": plot_data,
        "display_formatted_value": "Precomputed retained-epoch mains-frequency plot data (tracker-locked readings)",
        "source_artifact_key": artifact.get("source_file", "mains_frequency_context.v1.json"),
        "source_field_or_json_pointer": "/plot_data",
        "source_status": "available_in_saved_source",
    }
    chart = {
        "chart_id": chart_id,
        "status": "rendered_from_saved_values",
        "chart_specification_id": spec["policy_id"],
        "data": [trace],
        "policy_source": {
            "source_artifact_key": policy_artifact_name(ORDINARY_REPORT_POLICY_ID),
            "source_field_or_json_pointer": "/svg_policy/mains_frequency_context",
        },
        "chart_identity": f"{report_id}:{chart_id}",
    }
    # Five aligned panels share one saved y-domain: an overview followed by one
    # panel per refresh condition. Every available saved point is retained.
    left, right = 78.0, width - 22.0
    panel_top, panel_gap = 30.0, 8.0
    panel_height = (height - panel_top - 48.0 - 4 * panel_gap) / 5.0

    def x_coordinate(position: float) -> float:
        return left + ((position - 0.5) / run_count) * (right - left)

    def panel_y(frequency: float, panel_index: int) -> float:
        top_y = panel_top + panel_index * (panel_height + panel_gap)
        return top_y + panel_height - ((frequency - low) / (high - low)) * panel_height

    source_file = escape(str(trace["source_artifact_key"]), quote=True)
    panels = [("All conditions", None), ("72 Hz", 72), ("80 Hz", 80), ("90 Hz", 90), ("120 Hz", 120)]
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="{policy["svg_policy"]["view_box"]}" role="img" aria-labelledby="{chart_id}-title {chart_id}-description">',
        f'<title id="{chart_id}-title">Retained-epoch measured mains frequency</title>',
        f'<desc id="{chart_id}-description">Five aligned panels with a shared y-domain: all conditions, then 72, 80, 90, and 120 Hz.</desc>',
        f'<metadata data-chart-identity="{escape(chart["chart_identity"], quote=True)}" data-source-file="{source_file}" data-source-field="/plot_data" data-panel-count="5" data-shared-y-low-hz="{low:g}" data-shared-y-high-hz="{high:g}"/>',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="{right:.3f}" y="18" text-anchor="end" font-family="system-ui, sans-serif" font-size="9">Nominal {nominal:.2f} Hz reference; shared y-domain</text>',
    ]
    span = high - low
    step = 0.05 if span <= 0.3 + 1e-9 else max(0.1, nice_step(span, 5))
    first = math.ceil(low / step - 1e-9)
    y_ticks = [round(index * step, 6) for index in range(first, math.floor(high / step + 1e-9) + 1)]
    available_count = 0
    missing_count = sum(item["locked_epoch_median_hz"] is None for item in observations)
    for panel_index, (panel_title, refresh_filter) in enumerate(panels):
        top_y = panel_top + panel_index * (panel_height + panel_gap)
        bottom_y = top_y + panel_height
        nominal_y = panel_y(nominal, panel_index)
        lines.extend([
            f'<rect x="{left:.3f}" y="{top_y:.3f}" width="{right-left:.3f}" height="{panel_height:.3f}" fill="#f8fafc" stroke="#cbd5e1"/>',
            f'<line x1="{left:.3f}" y1="{nominal_y:.3f}" x2="{right:.3f}" y2="{nominal_y:.3f}" stroke="#172033" stroke-width="1" stroke-dasharray="5 4"/>',
            f'<text x="{left + 4:.3f}" y="{top_y + 10:.3f}" text-anchor="start" font-family="system-ui, sans-serif" font-size="9" font-weight="700">{panel_title}</text>',
        ])
        # pm574 B5: intermediate ticks at round steps (0.1 Hz, or 0.05 Hz on a narrow range).
        for tick in y_ticks:
            tick_y = panel_y(tick, panel_index)
            lines.extend([
                f'<line x1="{left - 4:.3f}" y1="{tick_y:.3f}" x2="{left:.3f}" y2="{tick_y:.3f}" stroke="#475569"/>',
                f'<line x1="{left:.3f}" y1="{tick_y:.3f}" x2="{right:.3f}" y2="{tick_y:.3f}" stroke="#e2e8f0" stroke-width="0.6" data-gridline="true"/>',
                f'<text x="{left - 6:.3f}" y="{tick_y + 3:.3f}" text-anchor="end" font-family="system-ui, sans-serif" font-size="8" data-axis-tick="{tick:.2f}">{tick:.2f}</text>',
            ])
        for item in observations:
            median = item["locked_epoch_median_hz"]
            if median is None or (refresh_filter is not None and item.get("refresh_hz") != refresh_filter):
                continue
            available_count += int(panel_index == 0)
            lines.append(_marker(item, x_coordinate(float(item["plot_position"])), panel_y(float(median), panel_index)))
    final_panel_bottom = panel_top + 4 * (panel_height + panel_gap) + panel_height
    for run_position in run_axis_ticks(run_count):
        x = x_coordinate(float(run_position))
        lines.extend([
            f'<line x1="{x:.3f}" y1="{final_panel_bottom:.3f}" x2="{x:.3f}" y2="{final_panel_bottom + 4:.3f}" stroke="#475569"/>',
            f'<text x="{x:.3f}" y="{final_panel_bottom + 15:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="9" data-run-label="{run_position}">{run_position}</text>',
        ])
    lines.extend([
        f'<text x="14" y="{height/2:.3f}" transform="rotate(-90 14 {height/2:.3f})" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10">Epoch median mains frequency (Hz)</text>',
        f'<text x="{(left+right)/2:.3f}" y="{height-5:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="10">Accepted Run (the epochs of each Run in recording order)</text>',
        f'<g data-available-lock-epoch-count="{available_count}" data-missing-lock-epoch-count="{missing_count}"/>',
    ])
    if available_count == 0:
        lines.append(f'<text x="{(left+right)/2:.3f}" y="{height/2:.3f}" text-anchor="middle" font-family="system-ui, sans-serif" font-size="12" fill="#5c677d">Epoch medians unavailable</text>')
    lines.append('</svg>')
    return chart, "\n".join(lines) + "\n"


__all__ = ["PLOT_SCHEMA", "build_mains_frequency_chart"]
