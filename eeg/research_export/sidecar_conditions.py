"""Per-condition tidy results of the sidecar, read from a SAVED and VERIFIED analysis.

Nothing is computed here: values are the arrays the analysis already saved, reshaped to one
row per Run x condition x channel x measure. The analysis folder is verified with the
research export's own authority check (``authority.verify_ordinary_source``, which also
refuses technical-validation-derived analyses); the component list comes
``csv_tables.build_tables`` (``component_registry.csv``) on the same verified source.

Stream order of the saved per-component arrays is ``eeg.analysis.scientific_policy.STREAMS``
(``sd`` then ``wireless``); the saved run-FEATURE arrays use the other order, (wireless, sd).
 corrected ``csv_tables`` to label ``run_differences_db`` with ``ANALYSIS_STREAMS``, the same
order; tests/test_sidecar_stream_order.py pins that both exporters agree. This module does not use
that table.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from eeg.analysis.scientific_policy import CONDITIONS, STREAMS

from .authority import verify_ordinary_source
from .contracts import OrdinaryExportSourceRef, ResearchExportError
from .csv_tables import build_tables, write_csv

CONDITION_NAMES = {c: f"{c} Hz refresh rate" for c in CONDITIONS}
STREAM_LABELS = {"sd": "OpenBCI SD card (250 Hz)", "wireless": "Live wireless stream (125 Hz)"}
MEASURES = {
    "target_power_db": "Run power at the component's target frequency, this condition [dB, 10*log10 uV^2]",
    "run_effect_db": "Run effect: active refresh condition minus its controls [dB]",
    "group_channel_active_power_db": "Group-level channel power at the target frequency, all Runs [dB uV^2]",
    "group_channel_effect_db": "Group-level channel effect, refresh minus controls, all Runs [dB]",
}
STATUS_VALUES = {"available": "Value present", "missing": "Value not available in the saved analysis (blank)"}
CONDITION_COLUMNS = (
    "run_id", "run_slot", "component_id", "harmonic", "condition_hz", "active_condition_hz",
    "declared_condition_rate_hz", "stream",
    "channel", "channel_label", "target_frequency_hz", "measure", "value", "unit", "status",
)
ALL_RUNS = "all_runs"
ALL_CHANNELS = "all_channels"


def _json(path: Path) -> dict:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def _bad(message: str) -> ResearchExportError:
    return ResearchExportError("analysis_array_unexpected", message)


def find_analysis_candidates(data_root, selection: dict) -> list[str]:
    """Analysis ids (newest first) whose accepted inputs are all FINAL attempts of the selection."""
    final = {(i["run_id"], i["attempt_id"]) for i in selection["final"]}
    base = Path(data_root) / "analyses" / "experiment1"
    found = []
    if not base.is_dir() or not final:
        return found
    for folder in sorted(base.iterdir(), reverse=True):
        if not folder.name.startswith("analysis_"):
            continue
        try:
            manifest = _json(folder / "analysis_manifest.json")
        except (OSError, ValueError):
            continue
        accepted = {(r.get("run_id"), r.get("attempt_id")) for r in manifest.get("accepted_inputs") or []}
        if accepted and accepted <= final:
            found.append(folder.name)
    return found


def _num(value):
    value = float(value)
    return value if math.isfinite(value) else None


def _row(**kw) -> dict:
    row = {k: kw.get(k) for k in CONDITION_COLUMNS}
    row["status"] = "available" if row["value"] is not None else "missing"
    return row


def build_conditions_table(data_root, analysis_id: str) -> tuple[list[dict], dict]:
    """Return ``(rows, info)`` for one saved analysis; raises ``ResearchExportError`` when refused.

    ``info`` = analysis_id, purpose, manifest_sha256, run_count, component_count.
    """
    data_root = Path(data_root)
    manifest_path = data_root / "analyses" / "experiment1" / analysis_id / "analysis_manifest.json"
    try:
        purpose = str(_json(manifest_path).get("purpose") or "")
    except (OSError, ValueError) as exc:
        raise ResearchExportError("ordinary_source_corrupt", "analysis manifest unreadable") from exc
    ref = OrdinaryExportSourceRef(source_kind="analysis", scientific_purpose=purpose, analysis_id=analysis_id)
    try:
        verified = verify_ordinary_source(ref, data_root)
    except ResearchExportError:
        raise
    except Exception as exc:  # AnalysisError and friends: the folder is refused
        raise ResearchExportError("analysis_verification_failed", str(exc)) from exc
    manifest, root = verified["manifest"], verified["root"]
    if manifest.get("execution_status") != "complete":
        raise ResearchExportError("analysis_not_complete", f"analysis execution_status is {manifest.get('execution_status')!r}")
    core, _ = build_tables([verified])
    components = {r["component_id"]: r for r in core["component_registry.csv"] if r.get("component_id")}
    out_root = root / "outputs" if (root / "outputs").is_dir() else root
    registry_path = out_root / "inputs" / "component_control_registry.v1.json"
    aliases = {}
    if registry_path.is_file():
        for item in _json(registry_path).get("components") or []:
            aliases[item.get("component_id")] = item.get("aliases_hz") or {}
    run_ids = [str(i.get("run_id") or "") for i in manifest.get("ordered_run_features") or []]
    rows: list[dict] = []
    stream_names = list(STREAMS)
    for cid in sorted(components):
        meta = components[cid]
        active = meta.get("condition_hz")
        active = int(active) if active not in (None, "") else None
        base = dict(component_id=cid, harmonic=meta.get("harmonic"), active_condition_hz=active)

        def target(stream):
            value = (aliases.get(cid) or {}).get(stream)
            return None if value is None else float(value)

        cells = out_root / "components" / cid / "run_cells_db.f64.npy"
        if cells.is_file():
            arr = np.load(cells, allow_pickle=False)
            if arr.ndim != 3 or arr.shape[1:] != (len(stream_names), len(CONDITIONS)):
                raise _bad(f"{cid}/run_cells_db shape {arr.shape} is not (runs, {len(stream_names)}, {len(CONDITIONS)})")
            for r in range(arr.shape[0]):
                for s, stream in enumerate(stream_names):
                    for c, cond in enumerate(CONDITIONS):
                        rows.append(_row(**base, run_id=run_ids[r] if r < len(run_ids) else "", run_slot=r + 1,
                                         condition_hz=cond, stream=stream, channel=ALL_CHANNELS, channel_label=ALL_CHANNELS,
                                         target_frequency_hz=target(stream), measure="target_power_db",
                                         value=_num(arr[r, s, c]), unit="dB (10*log10 of uV^2)"))
        diff = out_root / "components" / cid / "run_differences_db.f64.npy"
        if diff.is_file():
            arr = np.load(diff, allow_pickle=False)
            if arr.ndim != 2 or arr.shape[1] != len(stream_names):
                raise _bad(f"{cid}/run_differences_db shape {arr.shape} is not (runs, {len(stream_names)})")
            for r in range(arr.shape[0]):
                for s, stream in enumerate(stream_names):
                    rows.append(_row(**base, run_id=run_ids[r] if r < len(run_ids) else "", run_slot=r + 1,
                                     condition_hz=active, stream=stream, channel=ALL_CHANNELS, channel_label=ALL_CHANNELS,
                                     target_frequency_hz=target(stream), measure="run_effect_db",
                                     value=_num(arr[r, s]), unit="dB (refresh minus controls)"))
    rows.extend(_topography_rows(root, components))
    # pm256 (F): the declared display rate (board clock) of each row's condition, from the
    # record the analysis copied into its inputs; blank when the analysis has no such copy.
    declared_path = out_root / "inputs" / "declared_display_rates.v1.json"
    declared = (_json(declared_path).get("rates_hz") or {}) if declared_path.is_file() else {}
    for row in rows:
        value = declared.get(str(row.get("condition_hz")))
        row["declared_condition_rate_hz"] = None if value is None else float(value)
    info = {"analysis_id": analysis_id, "purpose": purpose, "manifest_sha256": _sha(manifest_path),
            "run_count": len(run_ids), "component_count": len(components), "row_count": len(rows)}
    return rows, info


def _sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _topography_rows(root: Path, components: dict) -> list[dict]:
    descriptor = root / "figure_data" / "spatial_topographies.v1.json"
    if not descriptor.is_file():
        return []
    spec = _json(descriptor)
    meta = spec.get("array_metadata") or {}
    channels = list(spec.get("channel_order") or [])
    rows: list[dict] = []
    for key, order_key, measure, unit in (
        ("channel_values_db", "map_order", "group_channel_active_power_db", "dB uV^2"),
        ("effect_channel_values_db", "effect_map_order", "group_channel_effect_db", "dB (refresh minus controls)"),
    ):
        entry = meta.get(key)
        if not entry:
            continue
        path = root / str(entry["path"])
        if not path.is_file():
            continue
        arr = np.load(path, allow_pickle=False)
        order = spec.get(order_key) or []
        if arr.ndim != 2 or arr.shape[1] != len(channels) or arr.shape[0] < len(order):
            raise _bad(f"spatial_topographies {key} shape {arr.shape} does not match its map order / channel order")
        for index, item in enumerate(order):
            cid = item.get("component_id")
            if cid not in components:
                continue  # not a component map (e.g. a mains map)
            for ch, label in enumerate(channels):
                rows.append(_row(run_id=ALL_RUNS, run_slot=None, component_id=cid, harmonic=item.get("harmonic"),
                                 condition_hz=item.get("active_condition_hz"), active_condition_hz=item.get("active_condition_hz"),
                                 stream=item.get("stream"), channel=f"CH{ch + 1}", channel_label=label,
                                 target_frequency_hz=item.get("target_frequency_hz"), measure=measure,
                                 value=_num(arr[index, ch]), unit=unit))
    return rows


def _col(name, label, unit, typ, source, definition, values=None):
    return {"name": name, "label": label, "unit": unit, "type": typ, "values": values,
            "source_field": source, "definition": definition}


def conditions_codebook(info: dict) -> dict:
    cond = {str(k): v for k, v in CONDITION_NAMES.items()}
    columns = [
        _col("run_id", "Run identifier ('all_runs' for group-level rows)", "", "string", "analysis_manifest.json ordered_run_features", "Run slot folder, e.g. run_001; 'all_runs' marks a group-level channel map"),
        _col("run_slot", "Run slot number", "", "integer", "position in ordered_run_features", "Planned Run slot, 1 to the planned Run count; blank for group-level rows"),
        _col("component_id", "Interference component", "", "string", "components/<id>/", "Refresh-rate component, e.g. condition_72_h1 (active condition and harmonic)"),
        _col("harmonic", "Harmonic number", "", "integer", "component_control_registry.v1.json harmonic", "Harmonic of the refresh rate that the component tracks"),
        _col("condition_hz", "Refresh-rate condition", "Hz", "integer", "run_cells_db axis 2 / active_condition_hz", "Condition the value belongs to (target_power_db: the Run's condition; other measures: the component's active condition)", cond),
        _col("active_condition_hz", "Active refresh-rate condition of the component", "Hz", "integer", "component_control_registry.v1.json active_condition_hz", "Refresh rate at which the component's interference is expected", cond),
        _col("declared_condition_rate_hz", "Declared display rate of the condition (board clock)", "Hz", "float", "inputs/declared_display_rates.v1.json rates_hz", "The headset's declared refresh rate for condition_hz in cycles per EEG board clock second (the rate the component frequencies are computed from); blank when the analysis carries no declared record"),
        _col("stream", "EEG stream", "", "string", "scientific_policy.STREAMS order of the saved arrays", "Recording the value comes from", STREAM_LABELS),
        _col("channel", "Channel (CHn) or 'all_channels'", "", "string", "figure_data/spatial_topographies channel_order", "Cyton+Daisy channel index CH1..CH16; run-level measures pool all channels"),
        _col("channel_label", "Electrode label", "", "string", "figure_data/spatial_topographies channel_order", "10-20 label of the channel; 'all_channels' when pooled"),
        _col("target_frequency_hz", "Aliased target frequency of the stream", "Hz", "float", "component_control_registry.v1.json aliases_hz", "Frequency the component appears at in this stream (wireless alias or SD frequency)"),
        _col("measure", "Measure", "", "string", "see value labels", "Which saved quantity 'value' holds", MEASURES),
        _col("value", "Value (unit depends on measure; see measure value labels)", "dB (see measure)", "float", "run_cells_db / run_differences_db / spatial_topographies arrays", "The saved number, unchanged; blank when the analysis has no value"),
        _col("unit", "Unit of the value", "", "string", "this table", "Unit text of the measure on this row"),
        _col("status", "Value status", "", "string", "this table", "available when value is present", STATUS_VALUES),
    ]
    assert tuple(c["name"] for c in columns) == CONDITION_COLUMNS
    return {"schema": "eeg_vr_emi_results_conditions_codebook.v1", "table": "results_conditions.csv",
            "granularity": "one row per Run x condition x channel x measure (group-level rows have run_id 'all_runs')",
            "source_analysis": info, "columns": columns}


def write_conditions_files(out_dir: Path, rows: list[dict], info: dict) -> dict:
    out_dir = Path(out_dir)
    write_csv(out_dir / "results_conditions.csv", list(CONDITION_COLUMNS), rows)
    codebook = conditions_codebook(info)
    (out_dir / "results_conditions_codebook.json").write_text(json.dumps(codebook, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_csv(out_dir / "results_conditions_codebook.csv",
              ["column", "label", "unit", "type", "allowed_values", "source_field", "definition"],
              [{"column": c["name"], "label": c["label"], "unit": c["unit"], "type": c["type"],
                "allowed_values": "; ".join(f"{k}={v}" for k, v in (c["values"] or {}).items()),
                "source_field": c["source_field"], "definition": c["definition"]} for c in codebook["columns"]])
    return codebook


def resolve_conditions(data_root, selection: dict) -> dict:
    """Decide the per-condition case. Returns ``{"status": "included"|"none"|"refused", ...}``."""
    candidates = find_analysis_candidates(data_root, selection)
    if not candidates:
        return {"status": "none"}
    analysis_id = candidates[0]
    try:
        rows, info = build_conditions_table(data_root, analysis_id)
    except ResearchExportError as exc:
        return {"status": "refused", "analysis_id": analysis_id, "reason_code": exc.code, "message": str(exc)}
    return {"status": "included", "rows": rows, "info": info}
