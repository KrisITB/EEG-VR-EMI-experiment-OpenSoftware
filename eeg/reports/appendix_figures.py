"""Deterministic appendix figures rendered from saved analysis-owned data."""

from __future__ import annotations

from html import escape
import io
import json
import re

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from . import polish
from .formatting import p_relation
from .mains_figure import MAX_RUN_TICKS, run_axis_ticks as mains_run_axis_ticks
from .contracts import ReportError, leave_one_out_older_schema
from .report_model import planned_run_count
from .report_text import run_wording


WIDTH, HEIGHT, DPI = 10.0, 4.1666666667, 100
BLUE, GREEN = "#2563eb", "#15803d"
RECORDING_NAME = {"sd": "SD-card", "wireless": "Live-stream"}
MAP_DISPLAY_LABELS = {
    "sd_condition": "SD-card refresh rate",
    "wireless_condition": "Live-stream refresh rate",
    "stream_condition_difference": "Recording × refresh rate",
}


def _json(authority: dict, key: str) -> tuple[dict, dict]:
    artifact = authority["artifacts"].get(key)
    if not artifact:
        raise ReportError("source_artifact_mismatch", f"Missing saved appendix figure data: {key}")
    try:
        value = json.loads(artifact["path"].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError("source_artifact_mismatch", f"Invalid saved appendix figure data: {key}") from exc
    return value, artifact


def _array(authority: dict, metadata: dict) -> tuple[np.ndarray, dict]:
    key = str(metadata.get("path") or "")
    artifact = authority["artifacts"].get(key)
    if not artifact:
        raise ReportError("source_artifact_mismatch", f"Missing saved appendix figure array: {key}")
    try:
        values = np.load(artifact["path"], allow_pickle=False)
    except (OSError, ValueError) as exc:
        raise ReportError("source_artifact_mismatch", f"Invalid saved appendix figure array: {key}") from exc
    if list(values.shape) != metadata.get("shape") or values.dtype.str != metadata.get("dtype"):
        raise ReportError("source_artifact_mismatch", f"Saved appendix figure array contract failed: {key}")
    return values, artifact


def _trace(artifact: dict, pointer: str, value: object) -> dict:
    return {
        "field_id": pointer.strip("/").replace("/", ".") or "saved_figure_data",
        "saved_source_value": value,
        "display_formatted_value": str(value),
        "source_artifact_key": artifact["source_file"],
        "source_field_or_json_pointer": pointer,
        "source_status": "available_in_saved_source",
    }


def _chart(
    report_id: str,
    chart_id: str,
    data: list[dict],
    *,
    section_id: str,
    role: str,
    caption: dict,
) -> dict:
    return {
        "chart_id": chart_id,
        "status": "rendered_from_saved_values",
        "chart_specification_id": "experiment1_appendix_saved_diagnostics_matplotlib.v1",
        "data": data,
        "policy_source": {
            "source_artifact_key": "eeg/reports/appendix_figures.py",
            "source_field_or_json_pointer": "/build_appendix_figure_charts",
        },
        "chart_identity": f"{report_id}:{chart_id}",
        "section_id": section_id,
        "scientific_role": role,
        "caption": caption,
    }


def _svg(fig, chart: dict) -> str:
    pdf_stream = io.BytesIO()
    fig.savefig(
        pdf_stream,
        format="pdf",
        dpi=DPI,
        metadata={
            "Creator": "Experiment 1 deterministic appendix renderer",
            "CreationDate": None,
            "ModDate": None,
        },
        facecolor="white",
    )
    chart["_pdf_bytes"] = pdf_stream.getvalue()
    stream = io.StringIO()
    fig.savefig(
        stream,
        format="svg",
        dpi=DPI,
        metadata={"Date": None, "Creator": "Experiment 1 deterministic appendix renderer"},
        facecolor="white",
    )
    plt.close(fig)
    body = stream.getvalue()[stream.getvalue().index("<svg"):]
    body = re.sub(
        r"<svg[^>]*>",
        f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="420" viewBox="0 0 720 420" role="img" data-chart-identity="{escape(chart["chart_identity"], quote=True)}">',
        body,
        count=1,
    ).replace("xlink:href=", "href=")
    traces = "".join(
        f'<metadata data-source-file="{escape(str(item["source_artifact_key"]), quote=True)}" data-source-field="{escape(item["source_field_or_json_pointer"], quote=True)}"/>'
        for item in chart["data"]
    )
    return body.replace(">", ">" + traces, 1)


def _style():
    return plt.rc_context({
        "font.family": "DejaVu Sans",
        "font.size": 8.0,
        "axes.titlesize": 8.5,
        "axes.labelsize": 8.0,
        "svg.fonttype": "none",
        "svg.hashsalt": "experiment1-appendix-saved-v1",
        "figure.dpi": DPI,
        "savefig.dpi": DPI,
    })


def _map_display_label(map_id: str) -> str:
    try:
        return MAP_DISPLAY_LABELS[map_id]
    except KeyError as exc:
        raise ReportError("source_artifact_mismatch", f"Unsupported cluster/FDR map identity: {map_id}") from exc


def _diagnostic_figures(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    results = []
    w = run_wording(planned_run_count(authority))
    component_ids = sorted({
        key.split("/")[1]
        for key in authority["artifacts"]
        if key.startswith("components/") and key.endswith("/run_level_diagnostics.v1.json")
    })
    for component_id in component_ids:
        key = f"components/{component_id}/run_level_diagnostics.v1.json"
        value, artifact = _json(authority, key)
        chart_id = f"run_diagnostic_{component_id}"
        chart = _chart(
            report_id, chart_id,
            [_trace(artifact, "/pathways", "saved histogram and Q-Q coordinates for the SD card and the live stream")],
            section_id="appendix-a-full-methods",
            role="PREREGISTERED_DESCRIPTIVE_DIAGNOSTIC",
            caption={
                "title": f"{component_id} Run-level histogram and Q-Q diagnostics",
                "method": f"Saved eight-bin histograms and saved standard-normal Q-Q coordinates for {w.runs} Run effects.",
                "scope": "SD-card and live-stream diagnostics are displayed together.",
                "units": "Active minus control (dB); theoretical standard-normal quantile.",
                "stream_condition": f"Each recording contains the same {w.runs} labelled Runs used by primary inference.",
                "limitation": "Descriptive only; no method switching and no report-layer Shapiro-Wilk calculation.",
            },
        )
        with _style():
            fig, axes = plt.subplots(2, 2, figsize=(WIDTH, HEIGHT), dpi=DPI)
            for row_index, (stream, color) in enumerate((("sd", GREEN), ("wireless", BLUE))):
                pathway = (value.get("pathways") or {}).get(stream) or {}
                histogram = pathway.get("histogram") or {}
                edges = np.asarray(histogram.get("bin_edges_db") or [], dtype=float)
                counts = np.asarray(histogram.get("counts") or [], dtype=float)
                if len(edges) == len(counts) + 1 and len(counts):
                    axes[row_index, 0].bar(edges[:-1], counts, width=edges[1:] - edges[:-1], align="edge", color=color, alpha=0.78, edgecolor="white")
                axes[row_index, 0].axvline(0.0, color="#64748b", linewidth=0.9)
                include_zero(axes[row_index, 0], "x")
                axes[row_index, 0].set_title(f"{RECORDING_NAME[stream]} histogram (n={w.runs})")
                axes[row_index, 0].set_xlabel("Run effect (dB)")
                axes[row_index, 0].set_ylabel("Count")
                qq = pathway.get("qq_plot") or {}
                theoretical = np.asarray(qq.get("theoretical_quantiles") or [], dtype=float)
                ordered = np.asarray(qq.get("ordered_values_db") or [], dtype=float)
                axes[row_index, 1].scatter(theoretical, ordered, s=16, color=color)
                axes[row_index, 1].set_title(f"{RECORDING_NAME[stream]} Q-Q (saved coordinates)")
                axes[row_index, 1].set_xlabel("Theoretical normal quantile")
                axes[row_index, 1].set_ylabel("Ordered Run effect (dB)")
                shapiro = pathway.get("shapiro_wilk") or {}
                axes[row_index, 1].text(0.02, 0.96, f"Saved Shapiro W={shapiro.get('statistic', float('nan')):.3g}; p {p_relation(shapiro.get('p_value'))}", transform=axes[row_index, 1].transAxes, va="top", fontsize=7)
                for axis in axes[row_index]:
                    axis.grid(alpha=0.18)
            fig.suptitle(f"{component_id}: preregistered Run-level diagnostics")
            fig.tight_layout()
            results.append((chart, _svg(fig, chart)))
    return results


def omission_x_positions(count: int, analysis_basis: str | None = None, run_count: int | None = None) -> np.ndarray:
    """x for each omission row on a shared Run axis (1-N, N the planned Run count).

    A Run-basis row is plotted at its Run number; on the reversal-pair basis, pair k
    (Runs 2k-1 and 2k) is plotted at x = 2k - 0.5, midway between its two Runs.
    The basis is the rows' saved ``analysis_basis``; rows saved without one (older
    artifacts) are pair rows only when there is exactly one row per planned pair.
    """

    if analysis_basis is None and count == run_wording(run_count).pairs:
        analysis_basis = "reversal_pair_means"
    if analysis_basis == "reversal_pair_means":
        return 2.0 * np.arange(1, count + 1) - 0.5
    return np.arange(1, count + 1, dtype=float)


def include_zero(axis, which: str) -> None:
    """pm574 B6: an effect or difference axis always shows 0 (the reference value)."""

    low, high = axis.get_ylim() if which == "y" else axis.get_xlim()
    if low <= 0.0 <= high:
        return
    bounds = (min(low, 0.0), max(high, 0.0))
    (axis.set_ylim if which == "y" else axis.set_xlim)(*bounds)


def run_axis_ticks(shown: int) -> np.ndarray:
    """Tick positions for a Run axis 1..``shown``: every Run up to MAX_RUN_TICKS, else an even step.

    pm574 B4/B5: the same rule as the mains and Run-by-Run axes (code reuse:
    ``mains_figure.run_axis_ticks``), returned as an array for the leave-one-Run-out panel.
    """

    return np.asarray(mains_run_axis_ticks(shown), dtype=int)


#: Fewer Runs than this and leaving one out leaves too little to draw (PM pm446 item 7).
LEAVE_ONE_OUT_MINIMUM_RUNS = 3


def _influence_figures(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    results = []
    component_ids = sorted({
        key.split("/")[1]
        for key in authority["artifacts"]
        if key.startswith("components/") and key.endswith("/leave_one_run_out_primary.v2.json")
    })
    w = run_wording(planned_run_count(authority))
    for component_id in component_ids:
        key = f"components/{component_id}/leave_one_run_out_primary.v2.json"
        value, artifact = _json(authority, key)
        older = leave_one_out_older_schema(value)
        if older:
            raise ReportError(
                "source_artifact_mismatch",
                f"Saved leave-one-Run-out data {key} uses an older schema ({older}); "
                "re-run the analysis to produce the current per-recording format.",
            )
        chart_id = f"leave_one_run_out_{component_id}"
        chart = _chart(
            report_id, chart_id,
            [_trace(artifact, "/omissions_by_recording", f"saved omission refits per recording ({w.pairs} pairs or {w.runs} Runs, from the saved basis)")],
            section_id="appendix-a-full-methods",
            role="SENSITIVITY_ONLY",
            caption={
                "title": f"{component_id} leave-one-Run-out influence",
                "method": "Saved active-minus-control estimates after omitting each Run in turn.",
                "scope": "Influence of each omitted unit (reversal pair or Run, per the saved basis) on the SD-card and live-stream estimates.",
                "units": "Active minus control (dB).",
                "stream_condition": f"Full {w.runs}-Run estimates are shown as reference lines, one per recording.",
                "limitation": f"Influence diagnostic only; it does not replace the primary decision (n={w.runs} or {w.pairs} pair means).",
            },
        )
        by_recording = value.get("omissions_by_recording") or {}
        longest = max([len(rows) for rows in by_recording.values()] or [0])
        x = run_axis_ticks(w.runs if longest >= w.pairs else longest)
        if polish.LEAVE_ONE_OUT_MINIMUM_PANEL and planned_run_count(authority) < LEAVE_ONE_OUT_MINIMUM_RUNS:
            # PM pm446 item 7: below 3 Runs an omission leaves one Run or none, so the panel
            # says so in plain words instead of drawing empty axes.
            with _style():
                fig, axis = plt.subplots(figsize=(WIDTH, HEIGHT / 2), dpi=DPI)
                axis.set_axis_off()
                axis.text(
                    0.5, 0.5,
                    f"{component_id}: leave-one-Run-out needs at least {LEAVE_ONE_OUT_MINIMUM_RUNS} Runs; "
                    f"this campaign has {w.runs}.",
                    ha="center", va="center", fontsize=10, wrap=True,
                )
                results.append((chart, _svg(fig, chart)))
            continue
        with _style():
            fig, axis = plt.subplots(figsize=(WIDTH, HEIGHT), dpi=DPI)
            streams = (("sd", GREEN, "o"), ("wireless", BLUE, "s"))
            for stream, color, marker in (streams[::-1] if polish.LIVE_BEFORE_SD else streams):
                rows = list(by_recording.get(stream) or [])
                estimates = [row.get("mean_difference_db") for row in rows]
                full = ((value.get("full_24_run_primary") or {}).get(stream) or {}).get("mean_difference_db")
                basis = next((row.get("analysis_basis") for row in rows if row.get("analysis_basis")), None)
                axis.plot(omission_x_positions(len(rows), basis, w.runs), estimates, marker=marker, color=color, label=f"{RECORDING_NAME[stream]} omission estimate")
                if isinstance(full, (int, float)):
                    axis.axhline(full, color=color, linestyle="--", alpha=0.7, label=f"{RECORDING_NAME[stream]} full estimate")
            axis.axhline(0.0, color="#64748b", linewidth=0.9)
            include_zero(axis, "y")
            axis.set_xticks(x)
            axis.set_xticklabels([str(index) for index in x], fontsize=6)
            axis.set_xlabel("Run number (a reversal pair k is plotted between its Runs 2k-1 and 2k)")
            axis.set_ylabel("Recomputed active minus control (dB)")
            axis.set_title(f"{component_id}: leave-one-Run-out influence")
            axis.grid(alpha=0.18)
            axis.legend(fontsize=7, ncol=2)
            fig.tight_layout()
            results.append((chart, _svg(fig, chart)))
    return results


def _map_figures(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    results = []
    map_ids = sorted({
        key.split("/")[1]
        for key in authority["artifacts"]
        if key.startswith("maps/") and key.endswith("/cluster_fdr_figure_data.v1.json")
    })
    for map_id in map_ids:
        display_label = _map_display_label(map_id)
        key = f"maps/{map_id}/cluster_fdr_figure_data.v1.json"
        descriptor, artifact = _json(authority, key)
        arrays = {}
        traces = [_trace(artifact, "/display_provenance", descriptor.get("display_provenance"))]
        for name in ("f_value", "significant_cluster_membership_id", "fdr_rejected"):
            arrays[name], array_artifact = _array(authority, descriptor["array_metadata"][name])
            traces.append(_trace(array_artifact, "/", f"shape={list(arrays[name].shape)}"))
        chart_id = f"cluster_fdr_map_{map_id}"
        chart = _chart(
            report_id, chart_id, traces,
            section_id="appendix-a-full-methods",
            role="SUPPORTING_EXPLORATORY",
            caption={
                "title": f"{display_label} cluster/FDR map",
                "method": "Observed saved F statistic with saved cluster-FWE membership and pointwise BH-FDR rejection masks.",
                "scope": "Sensor x frequency location of supporting/exploratory structures.",
                "units": "Observed F; mask membership.",
                "stream_condition": "All 16 sensor labels are shown without interpolation.",
                "limitation": "SUPPORTING / EXPLORATORY; no permutation or FDR calculation occurs in the report layer.",
            },
        )
        frequency = np.asarray(descriptor.get("frequency_hz") or [], dtype=float)
        labels = list(descriptor.get("sensor_labels") or [])
        with _style():
            fig, axes = plt.subplots(2, 1, figsize=(WIDTH, 6.0), dpi=DPI, sharex=True)
            extent = [float(frequency[0]), float(frequency[-1]), 0.5, len(labels) + 0.5]
            image = axes[0].imshow(arrays["f_value"], origin="lower", aspect="auto", extent=extent, cmap="viridis", rasterized=True)
            axes[0].set_title("Observed repeated-measures F")
            fig.colorbar(image, ax=axes[0], label="F")
            overlay = np.zeros(arrays["f_value"].shape, dtype=float)
            overlay[arrays["significant_cluster_membership_id"] > 0] = 1.0
            overlay[arrays["fdr_rejected"] > 0] += 2.0
            masks = axes[1].imshow(overlay, origin="lower", aspect="auto", extent=extent, cmap="viridis", vmin=0, vmax=3, interpolation="nearest", rasterized=True)
            axes[1].set_title("Saved masks: 1 = cluster-FWE, 2 = FDR, 3 = both")
            fig.colorbar(masks, ax=axes[1], ticks=[0, 1, 2, 3], label="Saved mask code")
            for axis in axes:
                axis.set_yticks(np.arange(1, len(labels) + 1), labels, fontsize=6)
                axis.set_ylabel("Sensor")
            axes[1].set_xlabel("Frequency (Hz)")
            fig.suptitle(f"{display_label} - SUPPORTING / EXPLORATORY")
            fig.tight_layout()
            results.append((chart, _svg(fig, chart)))
    return results


def build_appendix_figure_charts(authority: dict, report_id: str) -> list[tuple[dict, str]]:
    """Render all promised appendix diagnostics from saved artifacts only."""

    # R7: below the minimum Run count the per-component histogram/Q-Q and leave-one-out pages are
    # not drawn; the appendix says so in one line each (eeg/reports/appendix.py). Only the decision
    # to skip is here; the drawing functions are unchanged.
    too_few = planned_run_count(authority) < LEAVE_ONE_OUT_MINIMUM_RUNS
    return [
        *([] if too_few else _diagnostic_figures(authority, report_id)),
        *([] if too_few else _influence_figures(authority, report_id)),
        *_map_figures(authority, report_id),
    ]


__all__ = ["build_appendix_figure_charts"]
