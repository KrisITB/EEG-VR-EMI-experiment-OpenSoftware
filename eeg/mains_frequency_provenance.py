"""Persist and summarize descriptive 50-Hz tracker acquisition context.

This module consumes snapshots already published by the authoritative
``eeg.coherent_frequency`` tracker.  It never estimates a frequency and its
outputs are not acquisition, QC, filtering, or confirmatory-analysis gates.
"""

from __future__ import annotations

import csv
import json
import math
import os
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence


SCHEMA_VERSION = "mains_frequency_provenance.v1"
DATASET_SCHEMA_VERSION = "mains_frequency_dataset_summary.v1"
NOMINAL_REFERENCE_HZ = 50.0
HISTORY_FILENAME = "mains_frequency_history.csv"
EPOCHS_FILENAME = "mains_frequency_epochs.csv"
SUMMARY_FILENAME = "mains_frequency_summary.json"

HISTORY_FIELDS = (
    "schema_version",
    "run_id",
    "attempt_id",
    "observation_index",
    "tracker_sequence_id",
    "acquisition_time_s",
    "acquisition_clock_domain",
    "elapsed_run_time_s",
    "stream_sample_coordinate",
    "sample_coordinate_semantics",
    "stream_generation",
    "epoch_index",
    "sequence_position",
    "refresh_hz",
    "epoch_relation",
    "tracker_state",
    "candidate_frequency_hz",
    "locked_frequency_hz",
    "prominence_db",
    "source_type",
    "source_identity",
    "workflow_identity",
    "tracker_schema_version",
    "tracker_window_seconds",
    "tracker_update_hz",
    "tracker_search_min_hz",
    "tracker_search_max_hz",
    "signal_source",
    "signal_filter",
    "tracker_lock_policy_json",
    "software_git_commit",
    "observed_at",
)

EPOCH_FIELDS = (
    "schema_version",
    "run_id",
    "attempt_id",
    "epoch_index",
    "sequence_position",
    "refresh_hz",
    "epoch_start_acquisition_time_s",
    "epoch_end_acquisition_time_s",
    "tracker_observation_count",
    "locked_observation_count",
    "lock_fraction",
    "acquiring_observation_count",
    "weak_observation_count",
    "mains_median_hz",
    "mains_mean_hz",
    "mains_min_hz",
    "mains_max_hz",
    "mains_standard_deviation_hz",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _optional_int(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _host_events_dir(attempt_dir: Path) -> Path:
    raw_host = attempt_dir / "raw" / "host_events"
    return raw_host if raw_host.parent.is_dir() else attempt_dir


def history_path(attempt_dir: str | Path) -> Path:
    return _host_events_dir(Path(attempt_dir)) / HISTORY_FILENAME


def derived_dir(attempt_dir: str | Path) -> Path:
    root = Path(attempt_dir)
    return root / "derived" / "mains_frequency" if (root / "derived").is_dir() else root


def _condition(payload: Mapping[str, object]) -> Mapping[str, object]:
    value = payload.get("condition")
    return value if isinstance(value, Mapping) else {}


def observation_epoch_context(
    events: Iterable[Mapping[str, object]], acquisition_time_s: float
) -> dict:
    """Resolve one observation against exact marker identities and intervals."""

    starts: dict[int, Mapping[str, object]] = {}
    closed: list[tuple[Mapping[str, object], float]] = []
    stabilization_start: Mapping[str, object] | None = None
    stabilizations: list[tuple[float, float | None]] = []
    for event in events:
        event_type = str(event.get("type") or "")
        timestamp = _optional_float(event.get("lsl_timestamp"))
        payload = event.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        sequence_index = _optional_int(payload.get("sequence_index"))
        if event_type == "CONDITION_START" and timestamp is not None and sequence_index is not None:
            starts[sequence_index] = event
        elif event_type == "CONDITION_END" and timestamp is not None and sequence_index is not None:
            start = starts.pop(sequence_index, None)
            if start is not None:
                closed.append((start, timestamp))
        elif event_type == "REFRESH_STABILIZATION_START" and timestamp is not None:
            stabilization_start = event
        elif event_type == "REFRESH_STABILIZATION_END" and timestamp is not None:
            start_time = _optional_float((stabilization_start or {}).get("lsl_timestamp"))
            if start_time is not None:
                stabilizations.append((start_time, timestamp))
            stabilization_start = None

    candidates = list(closed) + [(start, math.inf) for start in starts.values()]
    for start, end in candidates:
        start_time = _optional_float(start.get("lsl_timestamp"))
        payload = start.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        if start_time is None or not (start_time <= acquisition_time_s < end):
            continue
        sequence_index = _optional_int(payload.get("sequence_index"))
        condition = _condition(payload)
        return {
            "epoch_index": sequence_index,
            "sequence_position": sequence_index + 1 if sequence_index is not None else None,
            "refresh_hz": _optional_int(condition.get("rate_hz")),
            "epoch_relation": "inside_retained_epoch",
        }

    open_stabilization = _optional_float((stabilization_start or {}).get("lsl_timestamp"))
    if open_stabilization is not None:
        stabilizations.append((open_stabilization, None))
    if any(start <= acquisition_time_s < (end if end is not None else math.inf) for start, end in stabilizations):
        return {
            "epoch_index": None,
            "sequence_position": None,
            "refresh_hz": None,
            "epoch_relation": "refresh_stabilization",
        }
    return {
        "epoch_index": None,
        "sequence_position": None,
        "refresh_hz": None,
        "epoch_relation": "outside_retained_epoch",
    }


class MainsFrequencyProvenanceRecorder:
    """Append-only, flushed recorder for tracker observations during one attempt."""

    def __init__(
        self,
        attempt_dir: str | Path,
        *,
        run_id: str,
        attempt_id: str,
        workflow_identity: str,
        software_git_commit: str | None,
    ) -> None:
        self.attempt_dir = Path(attempt_dir)
        self.path = history_path(self.attempt_dir)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = str(run_id)
        self.attempt_id = str(attempt_id)
        self.workflow_identity = str(workflow_identity)
        self.software_git_commit = str(software_git_commit or "not_recorded")
        prior = load_history(self.path) if self.path.is_file() else []
        self._next_index = len(prior)
        self._origin_time_s = (
            _optional_float(prior[0].get("acquisition_time_s")) if prior else None
        )
        self._handle = self.path.open("a", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._handle, fieldnames=HISTORY_FIELDS)
        if self.path.stat().st_size == 0:
            self._writer.writeheader()
            self._handle.flush()

    def record(
        self,
        tracker_snapshot: Mapping[str, object],
        *,
        acquisition_time_s: float,
        epoch_context: Mapping[str, object],
    ) -> dict:
        acquisition_time = float(acquisition_time_s)
        if not math.isfinite(acquisition_time):
            raise ValueError("acquisition_time_s must be finite")
        if self._origin_time_s is None:
            self._origin_time_s = acquisition_time
        estimates = tracker_snapshot.get("estimates")
        estimates = estimates if isinstance(estimates, Mapping) else {}
        estimate = estimates.get("50")
        estimate = estimate if isinstance(estimate, Mapping) else {}
        state = str(estimate.get("lifecycle_state") or "ACQUIRING").upper()
        if state not in {"ACQUIRING", "LOCKED", "WEAK"}:
            state = "ACQUIRING"
        locked = _optional_float(estimate.get("locked_frequency_hz")) if state == "LOCKED" else None
        search_range = estimate.get("search_range_hz")
        search_range = search_range if isinstance(search_range, Sequence) else ()
        source_kind = str(tracker_snapshot.get("source_kind") or "unknown")
        source_type = "synthetic_emulator" if source_kind == "emulator" else (
            "real_hardware" if source_kind == "hardware" else source_kind
        )
        row = {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "observation_index": self._next_index,
            "tracker_sequence_id": _optional_int(tracker_snapshot.get("tracker_sequence_id")),
            "acquisition_time_s": acquisition_time,
            "acquisition_clock_domain": "lsl_local_clock.v1",
            "elapsed_run_time_s": acquisition_time - self._origin_time_s,
            "stream_sample_coordinate": _optional_int(tracker_snapshot.get("sample_end_index")),
            "sample_coordinate_semantics": "sample_end_index_exclusive",
            "stream_generation": tracker_snapshot.get("stream_generation"),
            "epoch_index": epoch_context.get("epoch_index"),
            "sequence_position": epoch_context.get("sequence_position"),
            "refresh_hz": epoch_context.get("refresh_hz"),
            "epoch_relation": epoch_context.get("epoch_relation"),
            "tracker_state": state,
            "candidate_frequency_hz": _optional_float(estimate.get("candidate_frequency_hz")),
            "locked_frequency_hz": locked,
            "prominence_db": _optional_float(estimate.get("prominence_db")),
            "source_type": source_type,
            "source_identity": tracker_snapshot.get("source_identity"),
            "workflow_identity": self.workflow_identity,
            "tracker_schema_version": tracker_snapshot.get("schema_version"),
            "tracker_window_seconds": _optional_float(tracker_snapshot.get("window_seconds")),
            "tracker_update_hz": _optional_float(tracker_snapshot.get("update_hz")),
            "tracker_search_min_hz": _optional_float(search_range[0]) if len(search_range) >= 2 else None,
            "tracker_search_max_hz": _optional_float(search_range[1]) if len(search_range) >= 2 else None,
            "signal_source": tracker_snapshot.get("signal_source"),
            "signal_filter": tracker_snapshot.get("signal_filter"),
            "tracker_lock_policy_json": json.dumps(
                tracker_snapshot.get("lock_policy") or {}, sort_keys=True, separators=(",", ":")
            ),
            "software_git_commit": self.software_git_commit,
            "observed_at": _now(),
        }
        self._writer.writerow({key: "" if row.get(key) is None else row.get(key) for key in HISTORY_FIELDS})
        self._handle.flush()
        self._next_index += 1
        return row

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.flush()
            self._handle.close()


def load_history(path_or_attempt: str | Path) -> list[dict]:
    path = Path(path_or_attempt)
    if path.is_dir():
        path = history_path(path)
    if not path.is_file():
        return []
    with path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != HISTORY_FIELDS:
            raise ValueError("mains-frequency history schema is invalid")
        rows = []
        for raw in reader:
            row = dict(raw)
            for key in (
                "observation_index", "tracker_sequence_id", "stream_sample_coordinate",
                "epoch_index", "sequence_position", "refresh_hz",
            ):
                row[key] = _optional_int(row.get(key))
            for key in (
                "acquisition_time_s", "elapsed_run_time_s", "candidate_frequency_hz",
                "locked_frequency_hz", "prominence_db", "tracker_window_seconds",
                "tracker_update_hz", "tracker_search_min_hz", "tracker_search_max_hz",
            ):
                row[key] = _optional_float(row.get(key))
            rows.append(row)
    return rows


def _frequency_statistics(rows: Iterable[Mapping[str, object]]) -> dict:
    values = [
        value
        for row in rows
        if str(row.get("tracker_state") or "").upper() == "LOCKED"
        for value in [_optional_float(row.get("locked_frequency_hz"))]
        if value is not None
    ]
    if not values:
        return {
            "mains_median_hz": None,
            "mains_mean_hz": None,
            "mains_min_hz": None,
            "mains_max_hz": None,
            "mains_standard_deviation_hz": None,
            "median_deviation_from_nominal_hz": None,
        }
    return {
        "mains_median_hz": statistics.median(values),
        "mains_mean_hz": statistics.fmean(values),
        "mains_min_hz": min(values),
        "mains_max_hz": max(values),
        "mains_standard_deviation_hz": statistics.pstdev(values),
        "median_deviation_from_nominal_hz": statistics.median(
            value - NOMINAL_REFERENCE_HZ for value in values
        ),
    }


def _counts(rows: Sequence[Mapping[str, object]]) -> dict:
    total = len(rows)
    state_counts = {
        state: sum(str(row.get("tracker_state") or "").upper() == state for row in rows)
        for state in ("ACQUIRING", "LOCKED", "WEAK")
    }
    locked = state_counts["LOCKED"]
    return {
        "tracker_observation_count": total,
        "locked_observation_count": locked,
        "lock_fraction": locked / total if total else None,
        "acquiring_observation_count": state_counts["ACQUIRING"],
        "acquiring_fraction": state_counts["ACQUIRING"] / total if total else None,
        "weak_observation_count": state_counts["WEAK"],
        "weak_fraction": state_counts["WEAK"] / total if total else None,
    }


def summarize_history(
    rows: Sequence[Mapping[str, object]],
    retained_intervals: Iterable[Mapping[str, object]],
    *,
    run_id: str,
    attempt_id: str,
) -> tuple[list[dict], dict]:
    """Build deterministic epoch and Run summaries from saved observations."""

    epoch_rows = []
    for interval in retained_intervals:
        if str(interval.get("interval_type") or "") != "stimulus_epoch":
            continue
        start = _optional_float(interval.get("start_lsl_timestamp"))
        end = _optional_float(interval.get("end_lsl_timestamp"))
        sequence_index = _optional_int(interval.get("sequence_index"))
        if start is None or end is None or end < start or sequence_index is None:
            continue
        selected = [
            row for row in rows
            if (timestamp := _optional_float(row.get("acquisition_time_s"))) is not None
            and start <= timestamp < end
        ]
        counts = _counts(selected)
        stats = _frequency_statistics(selected)
        epoch_rows.append({
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "epoch_index": sequence_index,
            "sequence_position": sequence_index + 1,
            "refresh_hz": _optional_int(interval.get("rate_hz")),
            "epoch_start_acquisition_time_s": start,
            "epoch_end_acquisition_time_s": end,
            **{key: counts[key] for key in (
                "tracker_observation_count", "locked_observation_count", "lock_fraction",
                "acquiring_observation_count", "weak_observation_count",
            )},
            **{key: stats[key] for key in (
                "mains_median_hz", "mains_mean_hz", "mains_min_hz",
                "mains_max_hz", "mains_standard_deviation_hz",
            )},
        })
    epoch_rows.sort(key=lambda row: row["epoch_index"])
    counts = _counts(rows)
    statistics_summary = _frequency_statistics(rows)
    return epoch_rows, {
        **counts,
        **statistics_summary,
        "nominal_reference_hz": NOMINAL_REFERENCE_HZ,
        "variation_metric": "population_standard_deviation_hz",
        "coverage_interpretation": (
            "insufficient locked tracker coverage for a robust descriptive summary"
            if counts["locked_observation_count"] == 0
            else "observed tracker coverage; no pass/fail threshold is applied"
        ),
    }


def _write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Mapping[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: "" if row.get(key) is None else row.get(key) for key in fieldnames})
    os.replace(temporary, path)


def _write_json(path: Path, value: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def export_mains_frequency_provenance(
    attempt_dir: str | Path,
    *,
    run_id: str,
    attempt_id: str,
    retained_intervals: Iterable[Mapping[str, object]],
    attempt_status: str,
    expected_retained_epoch_count: int | None = None,
) -> dict:
    """Regenerate software-neutral summaries from the persisted history CSV."""

    root = Path(attempt_dir)
    rows = load_history(root)
    intervals = list(retained_intervals)
    epochs, run_summary = summarize_history(
        rows, intervals, run_id=run_id, attempt_id=attempt_id
    )
    output = derived_dir(root)
    epoch_path = output / EPOCHS_FILENAME
    summary_path = output / SUMMARY_FILENAME
    _write_csv(epoch_path, EPOCH_FIELDS, epochs)
    complete = (
        str(attempt_status).lower() in {"stopped", "ended"}
        and expected_retained_epoch_count is not None
        and len(epochs) == int(expected_retained_epoch_count)
    )
    tracker = rows[0] if rows else {}
    summary = {
        "schema_version": SCHEMA_VERSION,
        "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
        "run_id": run_id,
        "attempt_id": attempt_id,
        "attempt_status": str(attempt_status),
        "attempt_complete": complete,
        "retained_epoch_summary_count": len(epochs),
        "expected_retained_epoch_count": expected_retained_epoch_count,
        "history_file": history_path(root).relative_to(root).as_posix(),
        "epoch_file": epoch_path.relative_to(root).as_posix(),
        "tracker_authority": "eeg.coherent_frequency.CoherentFrequencyLockController estimates['50']",
        "tracker_configuration": {
            key: tracker.get(key)
            for key in (
                "tracker_schema_version", "tracker_window_seconds", "tracker_update_hz",
                "tracker_search_min_hz", "tracker_search_max_hz", "signal_source",
                "signal_filter", "tracker_lock_policy_json", "software_git_commit",
            )
        },
        "elapsed_run_time_origin": "first_persisted_tracker_observation_for_attempt",
        "source_types": sorted({str(row.get("source_type")) for row in rows if row.get("source_type")}),
        "run_summary": run_summary,
        "epoch_summaries": epochs,
        "interpretation": {
            "nominal_is_reference_not_measurement": True,
            "unlocked_measured_frequency_is_unavailable": True,
            "lock_coverage_threshold": None,
            "affects_main_or_technical_validation_gate": False,
            "affects_filtering_or_notch": False,
            "used_by_confirmatory_model": False,
        },
        "generated_at": _now(),
    }
    _write_json(summary_path, summary)
    return summary


def aggregate_accepted_mains_frequency(
    data_root: str | Path,
    dataset_id: str,
    accepted_inputs: Sequence[Mapping[str, object]],
) -> dict:
    """Pool descriptive tracker observations for explicit accepted attempts only."""

    root = Path(data_root)
    all_rows: list[dict] = []
    runs = []
    plot_runs = []
    plot_observations = []
    plotted_frequencies = [NOMINAL_REFERENCE_HZ]
    for accepted_run_position, entry in enumerate(accepted_inputs, 1):
        run_id = str(entry.get("run_id") or "")
        attempt_id = str(entry.get("attempt_id") or "")
        attempt = root / "experiment1" / "main" / run_id / attempt_id
        summary_file = derived_dir(attempt) / SUMMARY_FILENAME
        summary = None
        if summary_file.is_file():
            try:
                summary = json.loads(summary_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                summary = None
        try:
            rows = load_history(attempt)
        except (OSError, ValueError):
            rows = []
        all_rows.extend(rows)
        epoch_summaries = (
            summary.get("epoch_summaries")
            if isinstance(summary, dict)
            and isinstance(summary.get("epoch_summaries"), list)
            else []
        )
        expected_epoch_count = (
            summary.get("expected_retained_epoch_count")
            if isinstance(summary, dict)
            else None
        )
        position_denominator = (
            int(expected_epoch_count)
            if isinstance(expected_epoch_count, int)
            and not isinstance(expected_epoch_count, bool)
            and expected_epoch_count > 0
            else max(len(epoch_summaries), 1)
        )
        plot_runs.append({
            "accepted_run_position": accepted_run_position,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "availability": "available" if isinstance(summary, dict) else "not_available",
            "expected_retained_epoch_count": expected_epoch_count,
            "retained_epoch_summary_count": len(epoch_summaries),
        })
        for epoch in epoch_summaries:
            if not isinstance(epoch, dict):
                continue
            sequence_position = epoch.get("sequence_position")
            if (
                not isinstance(sequence_position, int)
                or isinstance(sequence_position, bool)
                or sequence_position < 1
            ):
                continue
            median_hz = epoch.get("mains_median_hz")
            if (
                not isinstance(median_hz, (int, float))
                or isinstance(median_hz, bool)
                or not math.isfinite(float(median_hz))
            ):
                median_hz = None
            else:
                median_hz = float(median_hz)
                plotted_frequencies.append(median_hz)
            plot_observations.append({
                "accepted_run_position": accepted_run_position,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "retained_epoch_position": sequence_position,
                "plot_position": (
                    accepted_run_position
                    - 0.5
                    + (sequence_position - 0.5) / position_denominator
                ),
                "refresh_hz": epoch.get("refresh_hz"),
                "locked_epoch_median_hz": median_hz,
            })
        runs.append({
            "run_id": run_id,
            "attempt_id": attempt_id,
            "availability": "available" if isinstance(summary, dict) else "not_available",
            "run_summary": (summary or {}).get("run_summary"),
        })
    pooled_counts = _counts(all_rows)
    pooled_stats = _frequency_statistics(all_rows)
    usable_run_count = sum(
        bool((row.get("run_summary") or {}).get("locked_observation_count"))
        for row in runs
    )
    observed_low = min(plotted_frequencies)
    observed_high = max(plotted_frequencies)
    padding = max((observed_high - observed_low) * 0.1, 0.05)
    display_low = math.floor((observed_low - padding) * 10.0) / 10.0
    display_high = math.ceil((observed_high + padding) * 10.0) / 10.0
    if display_high - display_low < 0.2:
        display_low = NOMINAL_REFERENCE_HZ - 0.1
        display_high = NOMINAL_REFERENCE_HZ + 0.1
    return {
        "schema_version": DATASET_SCHEMA_VERSION,
        "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
        "dataset_id": str(dataset_id),
        "accepted_run_count": len(accepted_inputs),
        "accepted_runs_with_usable_tracker_data": usable_run_count,
        "study_summary": {
            **pooled_counts,
            **pooled_stats,
            "nominal_reference_hz": NOMINAL_REFERENCE_HZ,
            "accepted_run_count": len(accepted_inputs),
            "accepted_runs_with_usable_tracker_data": usable_run_count,
            "pooling_unit": "tracker_observations_from_accepted_runs",
            "variation_metric": "population_standard_deviation_hz",
            "lock_coverage_threshold": None,
            "coverage_interpretation": (
                "insufficient locked tracker coverage for a robust descriptive summary"
                if pooled_counts["locked_observation_count"] == 0
                else "observed pooled tracker coverage; no pass/fail threshold is applied"
            ),
        },
        "runs": runs,
        "plot_data": {
            "schema_version": "mains_frequency_retained_epoch_plot_data.v1",
            "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
            "x_axis": "accepted_run_position_with_retained_epochs_ordered_within_run",
            "y_axis": "locked_epoch_median_mains_frequency_hz",
            "nominal_reference_hz": NOMINAL_REFERENCE_HZ,
            "display_domain_hz": [display_low, display_high],
            "accepted_run_count": len(accepted_inputs),
            "runs": plot_runs,
            "observations": plot_observations,
            "missing_value_semantics": "gap_not_zero_and_no_nominal_fallback",
            "observation_unit": "retained_epoch_tracker_summary_not_independent_experimental_replicate",
        },
        "failed_attempts_in_headline_summary": False,
        "interpretation": "descriptive provenance only; tracker observations are not independent experimental samples",
    }


__all__ = [
    "DATASET_SCHEMA_VERSION", "EPOCHS_FILENAME", "EPOCH_FIELDS",
    "HISTORY_FILENAME", "HISTORY_FIELDS", "MainsFrequencyProvenanceRecorder",
    "NOMINAL_REFERENCE_HZ", "SCHEMA_VERSION", "SUMMARY_FILENAME",
    "aggregate_accepted_mains_frequency", "derived_dir",
    "export_mains_frequency_provenance", "history_path", "load_history",
    "observation_epoch_context", "summarize_history",
]
