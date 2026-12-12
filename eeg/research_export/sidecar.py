"""Day-to-day SIDECAR package: manifest, loaders, tidy Run-level results, SPSS syntax, README.

Nothing is copied: the sidecar sits beside the Run folders and only points at their files
(relative path, size, sha256). The strict BIDS-EEG dataset is a separate publish step
(``bids.py``). Only FINAL accepted attempts are listed as data; superseded or aborted
attempts are listed with their reason in the README and the codebook, never as data.

Results content: the saved ANALYSIS outputs are consumed through the
export pipeline's verified source sets (``eeg.research_export.csv_tables.build_tables`` needs
them, and they exist only after an analysis and a verified research export). The sidecar is
built day to day, so ``results_tidy.csv`` is always the RUN-LEVEL table (one row per final Run)
from files every Run already has. When a verified saved analysis of the campaign exists, the
per-condition table ``results_conditions.csv`` (``sidecar_conditions.py``) is added; otherwise the
package says so plainly. Nothing is ever recomputed here.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .csv_tables import write_csv
from .sidecar_conditions import resolve_conditions, write_conditions_files
from .spss import write_results_sps

SCHEMA = "eeg_vr_emi_sidecar.v1"
SD_SCALE_UV_PER_COUNT = 4.5 / (2 ** 23 - 1) / 24 * 1e6
LOADERS_SOURCE = Path(__file__).with_name("sidecar_loaders")
LOADER_FILES = ("load_live.py", "load_sd.py", "load_events.R", "load_live.R", "load_live.m")

# (selection key, manifest role, format, sampling rate, channel count, units)
FILE_ROLES = (
    ("sd_raw_path", "sd_raw", "openbci_sd_txt", 250.0, 16, "ADC counts (hex); uV = count * 4.5/(2^23-1)/24*1e6"),
    ("live_csv_path", "live_csv", "csv", 125.0, 16, "uV"),
    ("markers_csv_path", "markers", "csv", None, None, ""),
    ("condition_events_path", "condition_events", "jsonl", None, None, ""),
    ("run_manifest_path", "run_manifest", "json", None, None, ""),
)
MANIFEST_COLUMNS = (
    "campaign_id", "run_id", "attempt_id", "slot", "role", "path", "size_bytes", "sha256",
    "format", "sampling_rate_hz", "channel_count", "units",
)


def _load_sd_module():
    spec = importlib.util.spec_from_file_location("_sidecar_load_sd", LOADERS_SOURCE / "load_sd.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _rel(path: Path, data_root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(data_root.resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _manifest_rows(selection: dict, data_root: Path) -> list[dict]:
    rows = []
    for item in selection["final"]:
        for key, role, fmt, rate, channels, units in FILE_ROLES:
            path = item.get(key)
            if not path:
                continue
            path = Path(path)
            if not path.is_file():
                continue
            rows.append({
                "campaign_id": selection["campaign_id"], "run_id": item["run_id"],
                "attempt_id": item["attempt_id"], "slot": item.get("slot"), "role": role,
                "path": _rel(path, data_root), "size_bytes": path.stat().st_size,
                "sha256": sha256_file(path), "format": fmt, "sampling_rate_hz": rate,
                "channel_count": channels, "units": units,
            })
    return rows


# ---------------------------------------------------------------- tidy Run-level results

def _json(path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _count_lines_minus_header(path: Path) -> int:
    n = 0
    with open(path, "rb") as handle:
        for _ in handle:
            n += 1
    return max(0, n - 1)


def _seconds_between(start, stop) -> Optional[float]:
    try:
        a = datetime.fromisoformat(str(start))
        b = datetime.fromisoformat(str(stop))
        if a.tzinfo is None:
            a = a.replace(tzinfo=timezone.utc)
        if b.tzinfo is None:
            b = b.replace(tzinfo=timezone.utc)
        return round((b - a).total_seconds(), 3)
    except (TypeError, ValueError):
        return None


def _count_jsonl(path, key, value) -> Optional[int]:
    if not path or not Path(path).is_file():
        return None
    n = 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            if json.loads(line).get(key) == value:
                n += 1
        except ValueError:
            continue
    return n


RESULT_COLUMNS = (
    "run_id", "attempt_id", "slot", "started_at", "duration_s", "disposition", "sd_state",
    "live_sample_count", "sd_sample_count", "expected_condition_onsets", "issued_condition_onsets",
    "lost_condition_onsets", "timing_epochs_pass", "timing_epochs_warn", "timing_epochs_critical",
    "timing_worst_level", "live_discontinuity_count", "live_malformed_row_count",
    "live_railed_row_count", "live_integrity_status", "refresh_verification_status",
)

_LEVEL_ORDER = {"PASS": 0, "WARN": 1, "CRITICAL": 2}


def _result_row(item: dict, sd) -> dict:
    run_dir = Path(item["run_dir"]) if item.get("run_dir") else None
    manifest = _json(item["run_manifest_path"]) if item.get("run_manifest_path") else {}
    meta = manifest.get("operational_metadata") or {}
    row = {"run_id": item["run_id"], "attempt_id": item["attempt_id"], "slot": item.get("slot"),
           "started_at": item.get("started_at"),
           "duration_s": _seconds_between(item.get("started_at"), item.get("stopped_at")),
           "disposition": item.get("disposition") or meta.get("disposition")}
    sd_path = item.get("sd_raw_path")
    row["sd_state"] = "attached" if sd_path and Path(sd_path).is_file() else "missing"
    live = item.get("live_csv_path")
    row["live_sample_count"] = _count_lines_minus_header(Path(live)) if live and Path(live).is_file() else None
    row["sd_sample_count"] = sd.count_sd_rows(sd_path) if row["sd_state"] == "attached" else None
    expected = _count_jsonl(item.get("condition_events_path"), "event_type", "CONDITION_START")
    record = _json(run_dir / "derived" / "sd_session_record.v1.json") if run_dir else {}
    issued = None
    if record.get("markers_issued") is not None:
        issued = sum(1 for m in record["markers_issued"] if m.get("frame_type") == "CONDITION_ONSET")
    row["expected_condition_onsets"] = expected
    row["issued_condition_onsets"] = issued
    row["lost_condition_onsets"] = max(0, expected - issued) if expected is not None and issued is not None else None
    timing = _json(run_dir / "timing_qc.json") if run_dir else {}
    levels = [str(i.get("qc_level")) for i in timing.get("intervals", []) if i.get("interval_type") == "stimulus_epoch"]
    if levels:
        row["timing_epochs_pass"] = levels.count("PASS")
        row["timing_epochs_warn"] = levels.count("WARN")
        row["timing_epochs_critical"] = levels.count("CRITICAL")
        row["timing_worst_level"] = max(levels, key=lambda v: _LEVEL_ORDER.get(v, -1))
    wireless = _json(run_dir / "raw" / "wireless" / "recording_integrity" / "wireless_summary.v1.json") if run_dir else {}
    row["live_discontinuity_count"] = wireless.get("discontinuity_count")
    row["live_malformed_row_count"] = wireless.get("malformed_row_count")
    row["live_railed_row_count"] = wireless.get("railed_row_count")
    row["live_integrity_status"] = wireless.get("status")
    row["refresh_verification_status"] = refresh_adherence_status(run_dir) if run_dir else None
    return row


def refresh_adherence_status(run_dir: Path):
    """Audit A row 8 / B row M1 (pm144): the Run's refresh-adherence result, from the evidence the
    refresh procedure itself left (rows 10-15 of the limits table), never ``phase6b_summary``.

    A technical-validation Run that ran Main's refresh procedure has
    ``derived/tv_refresh_rows_10_16.v1.json`` (its ``overall``); a Main Run has the same rows in its
    ``qc.json`` ``threshold_checks`` ("failed" when any failed, else "passed"). ``None`` when the Run
    has neither (the procedure did not run, or Main QC has not scored it yet)."""

    from eeg.operational_qc.tv_refresh_rows import ROW_METRICS

    tv_rows = _json(run_dir / "derived" / "tv_refresh_rows_10_16.v1.json")
    if tv_rows.get("overall"):
        return tv_rows["overall"]
    checks = _json(run_dir / "qc.json").get("threshold_checks") or {}
    statuses = [
        str((checks.get(name) or {}).get("status"))
        for name, _metric in ROW_METRICS.values() if isinstance(checks.get(name), dict)
    ]
    if not statuses:
        return None
    return "failed" if "failed" in statuses else "passed" if set(statuses) == {"passed"} else "not_evaluable"


def _col(name, label, unit, typ, source, definition, values=None):
    return {"name": name, "label": label, "unit": unit, "type": typ, "values": values,
            "source_field": source, "definition": definition}


def results_codebook(selection: dict) -> dict:
    """Codebook of ``results_tidy.csv`` plus the attempts table (final and excluded)."""
    columns = [
        _col("run_id", "Run identifier", "", "string", "attempt folder name", "Run slot folder, e.g. run_001"),
        _col("attempt_id", "Attempt identifier", "", "string", "attempt folder name", "Final accepted attempt of the Run, e.g. attempt_01"),
        _col("slot", "Run slot number", "", "integer", "selection.slot", "Planned Run slot, 1 to the planned Run count"),
        _col("started_at", "Attempt start time (UTC, ISO 8601)", "", "string", "run_manifest.json operational_metadata.started_at", "Wall-clock start of the attempt"),
        _col("duration_s", "Attempt duration", "s", "float", "operational_metadata.completed_at - started_at", "Seconds between recorded start and stop"),
        _col("disposition", "Attempt disposition recorded by the system", "", "string", "operational_metadata.disposition", "Where the attempt stood when it was written (e.g. sd_attached)"),
        _col("sd_state", "SD card file state", "", "string", "raw/sd/*.TXT", "Whether the SD card text file is present in the Run folder",
             {"attached": "SD file present", "missing": "SD file absent"}),
        _col("live_sample_count", "Live (wireless) samples", "samples", "integer", "raw/wireless/continuous_eeg.csv", "Data rows in the live CSV (125 Hz)"),
        _col("sd_sample_count", "SD samples", "samples", "integer", "raw/sd/*.TXT", "Complete data rows in the SD file (250 Hz); the terminal partial row is not counted"),
        _col("expected_condition_onsets", "Condition onsets expected", "events", "integer", "raw/host_events/condition_events.v2.jsonl", "CONDITION_START events the host wrote (96 in a full Run)"),
        _col("issued_condition_onsets", "Condition-onset markers sent to the board", "events", "integer", "derived/sd_session_record.v1.json markers_issued", "CONDITION_ONSET frames the host recorded as sent"),
        _col("lost_condition_onsets", "Condition-onset markers not sent", "events", "integer", "expected - issued", "expected_condition_onsets minus issued_condition_onsets (not below 0)"),
        _col("timing_epochs_pass", "Stimulus epochs with timing QC PASS", "epochs", "integer", "timing_qc.json intervals", "Count of stimulus_epoch intervals with qc_level PASS"),
        _col("timing_epochs_warn", "Stimulus epochs with timing QC WARN", "epochs", "integer", "timing_qc.json intervals", "Count of stimulus_epoch intervals with qc_level WARN"),
        _col("timing_epochs_critical", "Stimulus epochs with timing QC CRITICAL", "epochs", "integer", "timing_qc.json intervals", "Count of stimulus_epoch intervals with qc_level CRITICAL"),
        _col("timing_worst_level", "Worst timing QC level of the Run", "", "string", "timing_qc.json intervals", "Worst qc_level over stimulus epochs",
             {"PASS": "Pass", "WARN": "Warning", "CRITICAL": "Critical"}),
        _col("live_discontinuity_count", "Live stream discontinuities", "events", "integer", "wireless_summary.v1.json discontinuity_count", "Gaps recorded in the live stream"),
        _col("live_malformed_row_count", "Live malformed rows", "rows", "integer", "wireless_summary.v1.json malformed_row_count", "Live rows that could not be parsed"),
        _col("live_railed_row_count", "Live railed rows", "rows", "integer", "wireless_summary.v1.json railed_row_count", "Live rows with a railed channel"),
        _col("live_integrity_status", "Live recording integrity status", "", "string", "wireless_summary.v1.json status", "Status of the live recording-integrity summary"),
        _col("refresh_verification_status", "Refresh adherence status", "", "string",
             "derived/tv_refresh_rows_10_16.v1.json overall (technical validation); qc.json threshold_checks rows 10-15 (Main)",
             "Result of the refresh-adherence limits (rows 10-15) for the Run; empty when not scored",
             {"passed": "All refresh rows passed", "failed": "A refresh row failed", "not_evaluable": "A refresh row could not be evaluated"}),
    ]
    assert tuple(c["name"] for c in columns) == RESULT_COLUMNS
    return {
        "schema": "eeg_vr_emi_results_codebook.v1",
        "campaign_id": selection["campaign_id"],
        "table": "results_tidy.csv",
        "granularity": "one row per final Run (Run-level; no analysis outputs were available or used)",
        "columns": columns,
        "attempts": {
            "final": [{"run_id": i["run_id"], "attempt_id": i["attempt_id"], "status": i.get("status")} for i in selection["final"]],
            "excluded": list(selection["excluded"]),
        },
    }


def _write_codebook(out_dir: Path, codebook: dict) -> None:
    (out_dir / "results_codebook.json").write_text(json.dumps(codebook, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    rows = [{"column": c["name"], "label": c["label"], "unit": c["unit"], "type": c["type"],
             "allowed_values": "; ".join(f"{k}={v}" for k, v in (c["values"] or {}).items()),
             "source_field": c["source_field"], "definition": c["definition"]} for c in codebook["columns"]]
    write_csv(out_dir / "results_codebook.csv",
              ["column", "label", "unit", "type", "allowed_values", "source_field", "definition"], rows)


# ---------------------------------------------------------------- README

def _software_identity() -> tuple[str, str]:
    commit, fingerprint = "not_recorded", "not_recorded"
    try:
        import subprocess
        repo = Path(__file__).resolve().parents[2]
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, check=False)
        if out.returncode == 0:
            commit = out.stdout.decode().strip() or commit
        from eeg.runtime_fingerprint import read_runtime_fingerprint
        fp = read_runtime_fingerprint(repo)
        fingerprint = fp.fingerprint + (" (uncommitted runtime changes)" if fp.dirty else "")
    except Exception:  # identity is informative; never block the build
        pass
    return commit, fingerprint


def _conditions_statement(cond: dict) -> str:
    if cond["status"] == "included":
        i = cond["info"]
        return (f"Per-condition results come from the saved, verified analysis `{i['analysis_id']}` "
                f"(manifest sha256 `{i['manifest_sha256']}`); no value was recomputed.")
    if cond["status"] == "refused":
        return (f"The saved analysis `{cond['analysis_id']}` was refused by the export verification "
                f"({cond['reason_code']}: {cond['message']}), so the per-condition results table is not included.")
    return "No verified analysis exists for this campaign yet, so the per-condition results table is not included."


def _readme(selection: dict, rows: list[dict], include_results: bool, cond: dict) -> str:
    commit, fingerprint = _software_identity()
    lines = [
        f"# Sidecar package - campaign {selection['campaign_id']}", "",
        "Small files that sit beside the Run folders and describe them. **Nothing is copied**: every data "
        "file is listed in `manifest.csv` with its path relative to the data root, size and sha256.", "",
        "## Files", "",
        "| file | what it is |", "|---|---|",
        "| `manifest.csv`, `manifest.json` | one row per data file of every final Run (role, path, size, sha256, rate, channels, units) |",
        "| `loaders/` | small readers: `load_live.py`, `load_sd.py` (Python; numpy, pandas, mne), `load_events.R`, `load_live.R` (base R), `load_live.m` (MATLAB or GNU Octave) |",
    ]
    if include_results:
        lines += [
            "| `results_tidy.csv` | Run-level table, one row per final Run (QC, timing, sample counts) |",
            "| `results_codebook.csv`, `results_codebook.json` | definition, unit, type and value labels of every column |",
            "| `results_runs.sps` | SPSS syntax that imports `results_tidy.csv` with labels (no `.sav` is written) |",
        ]
        if cond["status"] == "included":
            lines += [
                "| `results_conditions.csv` | per-condition table, one row per Run x condition x channel x measure, from the saved analysis |",
                "| `results_conditions_codebook.csv`, `results_conditions_codebook.json` | definition, unit, type, value labels (condition names) of every column |",
                "| `results_conditions.sps` | SPSS syntax that imports `results_conditions.csv` (condition names as value labels) |",
            ]
    lines += ["", "## Loading", "",
              "Python: `from load_live import load_live; raw = load_live('manifest.json', 'run_001', data_root='...')` "
              "(live CSV, microvolts, markers as annotations); `from load_sd import load_sd_raw` for the SD file.", "",
              "R: `source('load_live.R'); eeg <- load_live('manifest.csv', 'run_001', '<data root>')`.", "",
              "MATLAB or GNU Octave: `eeg = load_live('manifest.csv', 'run_001', '<data root>');` "
              "(`eeg.labels`, `eeg.data` samples x 17 with NaN for an empty cell, `eeg.sfreq`).", ""]
    if include_results:
        lines += ["SPSS: put each `.sps` file and its CSV in one folder and run the `.sps` "
                  "(edit the `/FILE=` path if they are elsewhere). `results_runs.sps` and `results_conditions.sps` "
                  "are separate datasets; open them one after the other.", ""]
        lines += ["## Per-condition results", "", _conditions_statement(cond), ""]
    lines += ["## Attempts", "", "Final accepted attempts (listed as data):", "",
              "| run | attempt | status |", "|---|---|---|"]
    for item in selection["final"]:
        lines.append(f"| {item['run_id']} | {item['attempt_id']} | {item.get('status', '')} |")
    lines += ["", "Excluded attempts (listed here and in the codebook, not as data):", ""]
    if selection["excluded"]:
        lines += ["| run | attempt | reason code | reason text | source |", "|---|---|---|---|---|"]
        for item in selection["excluded"]:
            text = str(item.get("reason_text", "")).replace("|", "/").replace("\n", " ")
            lines.append(f"| {item['run_id']} | {item['attempt_id']} | {item['reason_code']} | {text} | {item.get('source', '')} |")
    else:
        lines.append("None.")
    lines += [
        "", "## Licence and citation", "",
        "The published data are released under **CC0 1.0** (public domain dedication). CC0 needs no "
        "attribution, but please cite: [CITATION].", "",
        "## Software", "", f"- software commit: `{commit}`", f"- runtime fingerprint: `{fingerprint}`", "",
        "## Limitations", "",
        "- The live stream can have gaps (see `live_discontinuity_count`); the SD card does not.",
        "- The SD card and the live stream use different clocks. The SD card has no timestamp: sample i is "
        "at i / 250 s from its first row. Align them with the condition markers, not by wall-clock.",
        "- The live CSV is already scaled to microvolts; the SD file holds raw ADC counts "
        f"(uV per count = {SD_SCALE_UV_PER_COUNT:.9f}).",
        "- `results_tidy.csv` is Run-level only. The last SD row of a card file is "
        "usually cut by the firmware close and is not counted.", "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- entry point

def build_sidecar(data_root, campaign_id, out_dir, *, include_results: bool = True,
                  selection: Optional[dict] = None,
                  select: Optional[Callable] = None) -> dict:
    """Write the sidecar package into ``out_dir`` (a new folder chosen by the caller).

    ``selection`` (or ``select``) injects the final-attempt selection; by default
    ``eeg.research_export.bids_selection.select_final_attempts`` is used.
    Returns ``{"out_dir", "files", "run_count", "excluded_count", "include_results", "results_content", "conditions_status", "conditions_refusal"}`` where ``results_content`` is ``"conditions+run_level"``, ``"run_level"`` or None (results not requested).
    """
    data_root = Path(data_root)
    out = Path(out_dir)
    if selection is None:
        if select is None:
            from .bids_selection import select_final_attempts as select
        selection = select(data_root, campaign_id)
    out.mkdir(parents=True, exist_ok=True)
    rows = _manifest_rows(selection, data_root)
    cond = resolve_conditions(data_root, selection) if include_results else {"status": "none"}
    manifest = {
        "schema": SCHEMA, "campaign_id": selection["campaign_id"],
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data_root_hint": str(data_root.resolve()),
        "sd_scale_uv_per_count": SD_SCALE_UV_PER_COUNT,
        "columns": list(MANIFEST_COLUMNS), "files": rows,
        "per_condition_results": {
            "included": cond["status"] == "included",
            "statement": _conditions_statement(cond) if include_results else "Results were not requested.",
        },
        "attempts": {"final": [{"run_id": i["run_id"], "attempt_id": i["attempt_id"], "status": i.get("status")} for i in selection["final"]],
                     "excluded": list(selection["excluded"])},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_csv(out / "manifest.csv", list(MANIFEST_COLUMNS), rows)

    loaders = out / "loaders"
    loaders.mkdir(exist_ok=True)
    for name in LOADER_FILES:
        shutil.copyfile(LOADERS_SOURCE / name, loaders / name)

    written = ["manifest.json", "manifest.csv", "README.md", *[f"loaders/{n}" for n in LOADER_FILES]]
    if include_results:
        sd = _load_sd_module()
        result_rows = [_result_row(item, sd) for item in selection["final"]]
        write_csv(out / "results_tidy.csv", list(RESULT_COLUMNS), result_rows)
        codebook = results_codebook(selection)
        _write_codebook(out, codebook)
        write_results_sps(out / "results_tidy.csv", codebook, out / "results_runs.sps")
        written += ["results_tidy.csv", "results_codebook.csv", "results_codebook.json", "results_runs.sps"]
        if cond["status"] == "included":
            ccodebook = write_conditions_files(out, cond["rows"], cond["info"])
            write_results_sps(out / "results_conditions.csv", ccodebook, out / "results_conditions.sps")
            written += ["results_conditions.csv", "results_conditions_codebook.csv", "results_conditions_codebook.json", "results_conditions.sps"]
    (out / "README.md").write_text(_readme(selection, rows, include_results, cond), encoding="utf-8")
    content = None
    if include_results:
        content = "conditions+run_level" if cond["status"] == "included" else "run_level"
    return {"out_dir": str(out), "files": written, "run_count": len(selection["final"]),
            "excluded_count": len(selection["excluded"]), "include_results": include_results,
            "results_content": content,
            "conditions_status": cond["status"], "conditions_refusal": ({k: cond[k] for k in ("analysis_id", "reason_code", "message")} if cond["status"] == "refused" else None)}
