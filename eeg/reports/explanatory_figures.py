"""Fixed teaching diagrams for the results report (no data, no statistics).

Three schematic SVGs drawn from constants only: how a frequency folds back
(aliasing), how the live stream is built, and the analysis flow from recording
to test. They are the same in every report; nothing is read from an analysis,
so changing them never forces an analysis to be re-run.
"""

from __future__ import annotations

from html import escape

from eeg.contracts.canonical_json import canonical_json_bytes

from . import polish
from .contracts import ORDINARY_REPORT_POLICY_ID
from .policies import policy_artifact_name, report_policy, six_family_from_trace
from .report_text import run_wording, six_family_wording

_FONT = 'font-family="system-ui, sans-serif"'
_W, _H = 720, 420


def _fold(frequency: float, sampling_rate: float) -> float:
    return abs(frequency - sampling_rate * round(frequency / sampling_rate))


def _header(chart_id: str, title: str, identity: str, spec: dict, height: int = _H) -> list[str]:
    chart_model = {
        "chart_id": chart_id,
        "status": "fixed_teaching_diagram_no_data",
        "chart_specification_id": spec["policy_id"],
        "data": [],
    }
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_W}" height="{height}" viewBox="0 0 {_W} {height}" role="img" aria-labelledby="{chart_id}-title">',
        f'<title id="{chart_id}-title">{escape(title)}</title>',
        f'<metadata data-chart-identity="{identity}">{escape(canonical_json_bytes(chart_model).decode("utf-8"))}</metadata>',
        f'<rect x="0" y="0" width="{_W}" height="{height}" fill="#ffffff"/>',
        f'<text x="20" y="26" {_FONT} font-size="15" font-weight="700">{escape(title)}</text>',
    ]


def _box(x: float, y: float, w: float, h: float, lines: list[str], fill: str = "#eff6ff") -> list[str]:
    out = [f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" fill="{fill}" stroke="#1e3a8a"/>']
    step = 14.0
    start = y + h / 2 - (len(lines) - 1) * step / 2 + 4
    for i, text in enumerate(lines):
        out.append(
            f'<text x="{x + w / 2:.1f}" y="{start + i * step:.1f}" text-anchor="middle" {_FONT} font-size="11">{escape(text)}</text>'
        )
    return out


def _arrow(x1: float, y1: float, x2: float, y2: float, color: str = "#334155") -> list[str]:
    import math

    angle = math.atan2(y2 - y1, x2 - x1)
    left = (x2 - 8 * math.cos(angle - 0.4), y2 - 8 * math.sin(angle - 0.4))
    right = (x2 - 8 * math.cos(angle + 0.4), y2 - 8 * math.sin(angle + 0.4))
    return [
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{color}" stroke-width="1.6"/>',
        f'<polygon points="{x2:.1f},{y2:.1f} {left[0]:.1f},{left[1]:.1f} {right[0]:.1f},{right[1]:.1f}" fill="{color}"/>',
    ]


def aliasing_picture(identity: str, spec: dict) -> str:
    """Folding teaching diagram: each component's physical frequency, its fold, where it is recorded."""

    title = "How a frequency above the Nyquist limit folds back"
    # The page policy fixes this figure's canvas at 720 x 420, so the drawing is laid out on a
    # taller design canvas and scaled into it.
    design_h = 475.0
    scale = _H / design_h
    lines = _header("aliasing_folding_picture", title, identity, spec)
    lines.append(f'<g transform="scale({scale:.5f})">')
    colors = {1: "#2563eb", 2: "#0f766e", 3: "#b45309"}
    rates = (72, 80, 90, 120)
    panels = (
        ("SD card: 250 samples per second, Nyquist limit 125 Hz", 250.0, 44.0),
        ("Live stream: 125 samples per second, Nyquist limit 62.5 Hz", 125.0, 248.0),
    )
    left, right, top_hz = 60.0, 600.0, 360.0
    row_step = 11.0
    label_x = 622.0

    def x_of(frequency: float) -> float:
        return left + frequency / top_hz * (right - left)

    for title_text, rate, top in panels:
        limit = rate / 2.0
        lines.append(f'<text x="20" y="{top:.1f}" {_FONT} font-size="12" font-weight="600">{escape(title_text)}</text>')
        rows_top = top + 26.0
        rows_bottom = rows_top + 12 * row_step
        # fold points: every multiple of the Nyquist limit up to the 360 Hz end of the line
        k = 1
        while limit * k <= top_hz + 1e-9:
            x = x_of(limit * k)
            lines.append(
                f'<line x1="{x:.1f}" y1="{rows_top - 8:.1f}" x2="{x:.1f}" y2="{rows_bottom:.1f}" stroke="#94a3b8" stroke-dasharray="4 3"/>'
            )
            lines.append(
                f'<text x="{x:.1f}" y="{rows_top - 12:.1f}" text-anchor="middle" {_FONT} font-size="9" fill="#475569">fold {limit * k:g}</text>'
            )
            k += 1
        index = 0
        for harmonic in (1, 2, 3):
            for refresh in rates:
                physical = float(refresh * harmonic)
                folded = _fold(physical, rate)
                y = rows_top + index * row_step + 5.0
                index += 1
                color = colors[harmonic]
                xp, xf = x_of(physical), x_of(folded)
                if abs(physical - folded) > 1e-9:
                    lines += _arrow(xp - 4.0, y, xf + 2.0, y, color=color)
                    label = f"{physical:g} Hz \u2192 {folded:g} Hz"
                else:
                    label = f"{physical:g} Hz (stays)"
                lines.append(f'<circle cx="{xp:.1f}" cy="{y:.1f}" r="3.6" fill="#ffffff" stroke="{color}" stroke-width="1.6"/>')
                lines.append(f'<circle cx="{xf:.1f}" cy="{y:.1f}" r="3.6" fill="{color}"/>')
                lines.append(f'<text x="{label_x:.1f}" y="{y + 3.5:.1f}" {_FONT} font-size="10">{escape(label)}</text>')
        axis_y = rows_bottom + 4.0
        lines.append(f'<line x1="{left}" y1="{axis_y:.1f}" x2="{right}" y2="{axis_y:.1f}" stroke="#172033"/>')
        for tick in range(0, 351, 50):
            x = x_of(float(tick))
            lines.append(f'<line x1="{x:.1f}" y1="{axis_y:.1f}" x2="{x:.1f}" y2="{axis_y + 4:.1f}" stroke="#172033"/>')
            lines.append(f'<text x="{x:.1f}" y="{axis_y + 15:.1f}" text-anchor="middle" {_FONT} font-size="10">{tick}</text>')
        lines.append(f'<text x="{right:.1f}" y="{axis_y + 28:.1f}" text-anchor="end" {_FONT} font-size="10">Frequency (Hz), 0\u2013360</text>')
    lines.append(f'<text x="20" y="{design_h - 24:.0f}" {_FONT} font-size="11">Open circle = physical frequency of the component; filled circle = where it is recorded; arrow = the fold.</text>')
    lines.append(f'<text x="20" y="{design_h - 8:.0f}" {_FONT} font-size="11">Colour = harmonic: blue 1st, green 2nd, orange 3rd. Rows: nominal settings; the analysis uses the declared rates.</text>')
    lines.append("</g>")
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def live_stream_construction(identity: str, spec: dict) -> str:
    title = "How the live stream is built"
    lines = _header("live_stream_construction", title, identity, spec)
    lines += _box(30, 70, 150, 60, ["Cyton board", "channels 1-8", "250 samples/s"])
    lines += _box(30, 180, 150, 60, ["Daisy board", "channels 9-16", "250 samples/s"])
    lines += _arrow(180, 100, 250, 150)
    lines += _arrow(180, 210, 250, 170)
    lines += _box(250, 120, 170, 70, ["Wireless link", "sends every other sample,", "each the average of two"], "#fef9c3")
    lines += _arrow(420, 155, 490, 155)
    lines += _box(490, 105, 190, 100, ["BrainFlow pairs a Cyton", "and a Daisy sample into", "one 16-channel record", "125 records/s"], "#dcfce7")
    lines += _box(30, 290, 650, 55, ["The SD card on the Cyton keeps every sample: 250 samples per second, no averaging."], "#f1f5f9")
    lines.append(f'<text x="20" y="395" {_FONT} font-size="11">Halving the rate (and averaging pairs) is what moves interference to new frequencies on the live stream.</text>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def analysis_flow(identity: str, spec: dict) -> str:
    title = "The analysis from recording to test"
    lines = _header("analysis_flow_diagram", title, identity, spec)
    w = run_wording(spec.get("run_count"))
    steps = [
        ["1. Recording", "live stream or", "SD card"] if polish.LIVE_BEFORE_SD else ["1. Recording", "SD card or", "live stream"],
        ["2. Epochs", "96 epochs of", "10 s per Run"],
        ["3. Spectrum", "Welch power", "spectrum"],
        ["4. Target power", "power at the", "predicted frequency,", "each region"],
        ["5. On vs control", "refresh on minus", "safe rates, same", "recording"],
        ["6. One number", "per Run (dB)"],
        ["7. The test", f"over {w.runs} Runs", f"(or {w.pairs} pair means)"],
    ]
    positions = [(30, 60), (200, 60), (370, 60), (540, 60), (30, 190), (200, 190), (370, 190)]
    for (x, y), text in zip(positions, steps):
        lines += _box(x, y, 150, 80, text)
    lines += _arrow(180, 100, 200, 100)
    lines += _arrow(350, 100, 370, 100)
    lines += _arrow(520, 100, 540, 100)
    lines += _arrow(615, 140, 105, 190)
    lines += _arrow(180, 230, 200, 230)
    lines += _arrow(350, 230, 370, 230)
    lines.append(f'<text x="30" y="160" {_FONT} font-size="10" fill="#475569">(steps 1 to 4 repeat for every refresh rate and recording)</text>')
    lines += _box(540, 190, 150, 80, ["Raw data decide;", "filtered forms", "support"], "#fef9c3")
    lines += _box(30, 310, 660, 60, ["Four confirmatory families (the two 3rd-harmonic families exploratory), each with eight tests:", "the four refresh rates on two regions (whole head; Fp1 and Fp2), neither gating the other;", ("Holm correction over the eight tests of each family; each confirmatory family keeps its own 5% false-positive rate." if w.runs == 24 else f"Holm over the eight tests of each family, nominal 5%; error rates simulated for the registered count only, not {w.runs} Runs.")], "#dcfce7")
    lines.append("</svg>")
    if spec.get("six_family"):
        # stats-review S-F6: a pre-D-178 saved analysis holds six confirmatory families.
        lines = six_family_wording(lines)
    return "\n".join(lines) + "\n"


_BUILDERS = {
    "aliasing_folding_picture": aliasing_picture,
    "live_stream_construction": live_stream_construction,
    "analysis_flow_diagram": analysis_flow,
}


def build_explanatory_charts(
    report_model: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> list[tuple[dict, str]]:
    svg_policy = report_policy(report_policy_id)["svg_policy"]
    figures = svg_policy.get("explanatory_figures") or {}
    spec = {"policy_id": "experiment1_explanatory_figures.v1", "run_count": report_model.get("run_count")}
    if six_family_from_trace(report_model.get("policy_trace")):
        spec["six_family"] = True
    results = []
    for chart_id, builder in _BUILDERS.items():
        if chart_id not in figures:
            continue
        identity = f"{report_model['report_id']}:{chart_id}"
        svg = builder(identity, spec)
        chart = {
            "chart_id": chart_id,
            "status": "fixed_teaching_diagram_no_data",
            "chart_specification_id": spec["policy_id"],
            "data": [],
            "policy_source": {
                "source_artifact_key": policy_artifact_name(report_policy_id),
                "source_field_or_json_pointer": "/svg_policy/explanatory_figures",
            },
            "chart_identity": identity,
        }
        results.append((chart, svg))
    return results


__all__ = ["build_explanatory_charts"]
