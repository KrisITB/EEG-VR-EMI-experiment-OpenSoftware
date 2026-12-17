"""Diagnostic-only EEG Flightdeck snapshot assembly."""

from __future__ import annotations

import copy
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping


SCHEMA_VERSION = "eeg_flightdeck_snapshot.v1.2"
PURPOSE = "FLIGHTDECK_DIAGNOSTIC_SNAPSHOT"
SOFTWARE_VERSION = "1.0.1"
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
GIT_STATUS_EXCLUSIONS = (
    ":(exclude)preregistration_experiment1_revision_log.md",
    ":(exclude)audit_output/**",
    ":(exclude).w/**",
    ":(exclude).q*",
    ":(exclude).t*",
    ":(exclude).z*",
    ":(exclude).releases/d24/**",
    ":(exclude)logs/**",
)


def capture_process_git_provenance(
    *,
    captured_at: datetime | None = None,
    command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Resolve Git identity once for the code loaded by this process."""

    captured = captured_at or datetime.now(timezone.utc)
    common = {
        "captured_at": captured.isoformat().replace("+00:00", "Z"),
        "basis": "process_start",
        "tracked_tree_clean_scope": "tracked source tree excluding protected evidence/workspace paths",
    }
    try:
        commit_result = command_runner(
            ["git", "rev-parse", "HEAD"],
            cwd=REPOSITORY_ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        status_result = command_runner(
            [
                "git", "status", "--porcelain=v1", "--untracked-files=no", "--", ".",
                *GIT_STATUS_EXCLUSIONS,
            ],
            cwd=REPOSITORY_ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        commit = commit_result.stdout.strip()
        if not commit:
            raise ValueError("Git returned an empty HEAD")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {
            **common,
            "git_commit": None,
            "tracked_tree_clean": None,
            "warning": f"Git provenance unavailable at process start: {type(error).__name__}",
        }
    clean = not bool(status_result.stdout.strip())
    return {
        **common,
        "git_commit": commit,
        "tracked_tree_clean": clean,
        "warning": None if clean else "Tracked source tree had modifications at process start",
    }


def snapshot_filename(created_at: datetime) -> str:
    timestamp = created_at.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"eeg_flightdeck_snapshot_{timestamp}.json"


def _calculation_provenance(commit: str | None) -> list[dict[str, Any]]:
    common = {"git_commit": commit, "embedded_source_body": False}
    return [
        {
            **common,
            "quantity": "FFT and whole-head spectrum",
            "symbol": "wholeHeadSpectralSnapshot / computeFFT",
            "source_file": "static/modules/features/eeg_stream.js",
            "important_fixed_parameters": {
                "window": "Hann",
                "mean_removal": True,
                "fft_samples": 512,
                "aggregation": "arithmetic mean of per-channel linear power",
            },
        },
        {
            **common,
            "quantity": "whole-head spectrogram",
            "symbol": "appendSpectrogramColumn / wholeHeadSpectralSnapshot",
            "source_file": "static/modules/features/eeg_stream.js",
            "important_fixed_parameters": {
                "window": "Hann",
                "mean_removal": True,
                "update_interval_ms": 100,
                "history_seconds": 60,
                "newest_at_right": True,
            },
        },
        {
            **common,
            "quantity": "phase complex coefficients and group concentration",
            "symbol": "build_phase_diagnostic_snapshot / _batch_exact_hann_coefficients",
            "source_file": "eeg/phase.py",
            "important_fixed_parameters": {
                "window": "Hann",
                "mean_removal": True,
                "window_seconds": 2.0,
                "signal_source": "dashboard_data_raw_pre_notch_uv",
            },
        },
        {
            **common,
            "quantity": "25-Hz and 50-Hz coherent tracker",
            "symbol": "estimate_coherent_frequencies / CoherentFrequencyLockController.update",
            "source_file": "eeg/coherent_frequency.py",
            "important_fixed_parameters": {
                "search_bands_hz": {"25": [23.5, 26.5], "50": [48.5, 51.5]},
                "aggregation": "mean per-channel search-band-normalized power profiles",
            },
        },
        {
            **common,
            "quantity": "H2 predicted alias frequency",
            "symbol": "predict_mains_harmonic_alias_targets / alias_coordinate_hz",
            "source_file": "eeg/coherent_frequency.py; eeg/analysis/components.py",
            "source": "locked mains tracker",
        },
        {
            **common,
            "quantity": "H3 predicted alias frequency",
            "symbol": "predict_mains_harmonic_alias_targets / alias_coordinate_hz",
            "source_file": "eeg/coherent_frequency.py; eeg/analysis/components.py",
            "source": "locked mains tracker",
        },
        {
            **common,
            "quantity": "Cartesian coherent waveform",
            "symbol": "drawCoherentWaveform / coherentComponentSamples",
            "source_file": "static/modules/features/eeg_stream.js",
            "important_fixed_parameters": {
                "displayed_cycle_count": 3,
                "representation": "normalized coherent-component representation",
            },
        },
    ]


def _raw_excerpt(phase_snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    excerpt = dict((phase_snapshot or {}).get("raw_excerpt") or {})
    rows = copy.deepcopy(excerpt.get("rows_uv") or [])
    sample_indices = list(excerpt.get("sample_indices") or [])
    sample_rate = float(excerpt.get("sample_rate_hz") or (phase_snapshot or {}).get("sample_rate_hz") or 0.0)
    duration = len(rows) / sample_rate if sample_rate > 0 else 0.0
    requested_duration = 2.0
    captured_at_unix_s = (phase_snapshot or {}).get("created_at_unix_s")
    try:
        captured_at = datetime.fromtimestamp(
            float(captured_at_unix_s), timezone.utc
        ).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        captured_at = None
    return {
        "raw_excerpt_duration_s": duration,
        "requested_duration_s": requested_duration,
        "complete_requested_duration": duration >= requested_duration - 1e-9,
        "sample_rate_hz": sample_rate or None,
        "row_count": len(rows),
        "channel_count": len(rows[0]) if rows else 0,
        "channel_labels": list(excerpt.get("channel_labels") or []),
        "sample_indices": sample_indices,
        "sample_start_index": excerpt.get("sample_start_index", sample_indices[0] if sample_indices else None),
        "sample_end_index": excerpt.get("sample_end_index", sample_indices[-1] + 1 if sample_indices else None),
        "sample_index_interval": "start_inclusive_end_exclusive",
        "stream_time_s": [index / sample_rate for index in sample_indices] if sample_rate > 0 else [],
        "values_uv": rows,
        "units": "microvolts",
        "signal_source": excerpt.get("signal_source", "dashboard_data_raw_pre_notch_uv"),
        "signal_filter": excerpt.get("signal_filter", "raw_pre_notch"),
        "exact_unmodified_values": True,
        "decimated": False,
        "interpolated": False,
        "captured_at": captured_at,
        "diagnostic_sequence_id": (phase_snapshot or {}).get("diagnostic_sequence_id"),
        "stream_generation": (phase_snapshot or {}).get("stream_generation"),
    }


def validate_snapshot_integrity(snapshot: Mapping[str, Any]) -> list[str]:
    """Return concise structural errors for coordinate/value pairs in one snapshot."""

    errors: list[str] = []

    def paired(label: str, coordinates: Any, values: Any) -> None:
        if not isinstance(coordinates, list) or not isinstance(values, list):
            errors.append(f"{label}: paired arrays missing")
        elif len(coordinates) != len(values):
            errors.append(f"{label}: coordinate/value length mismatch")

    fft = snapshot.get("fft_spectrum") or {}
    paired("fft_spectrum", fft.get("frequency_hz"), fft.get("whole_head_values"))
    for index, channel in enumerate(fft.get("per_channel") or []):
        paired(
            f"fft_spectrum.per_channel[{index}]",
            channel.get("frequency_hz"),
            channel.get("values"),
        )

    spectrogram = snapshot.get("whole_head_spectrogram") or {}
    times = spectrogram.get("time_coordinate_s") or []
    frequencies = spectrogram.get("frequency_hz") or []
    matrix = spectrogram.get("value_matrix") or []
    if len(times) != len(matrix):
        errors.append("whole_head_spectrogram: time/matrix length mismatch")
    if any(not isinstance(row, list) or len(row) != len(frequencies) for row in matrix):
        errors.append("whole_head_spectrogram: frequency/matrix dimensions mismatch")

    cartesian = snapshot.get("cartesian_coherent_waveform") or {}
    for index, series in enumerate(cartesian.get("series") or []):
        paired(
            f"cartesian_coherent_waveform.series[{index}]",
            series.get("time_ms"),
            series.get("waveform"),
        )
    for target_index, target in enumerate(cartesian.get("targets") or []):
        for series_index, series in enumerate(target.get("series") or []):
            paired(
                f"cartesian_coherent_waveform.targets[{target_index}].series[{series_index}]",
                series.get("time_ms"),
                series.get("waveform"),
            )

    for identity, target in (snapshot.get("predicted_alias_targets") or {}).items():
        cartesian_target = target.get("cartesian") or {}
        for series_index, series in enumerate(cartesian_target.get("series") or []):
            paired(
                f"predicted_alias_targets.{identity}.cartesian.series[{series_index}]",
                series.get("time_ms"),
                series.get("waveform"),
            )

    raw = snapshot.get("raw_eeg_excerpt") or {}
    rows = raw.get("values_uv") or []
    indices = raw.get("sample_indices") or []
    if raw.get("row_count") != len(rows) or len(indices) != len(rows):
        errors.append("raw_eeg_excerpt: row count/index length mismatch")
    if any(not isinstance(row, list) or len(row) != 16 for row in rows):
        errors.append("raw_eeg_excerpt: EEG rows must each contain 16 channels")

    entries = (
        ((snapshot.get("phase_vector") or {}).get("recent_group_phase_history") or {}).get("entries")
        or []
    )
    required = {"timestamp_ms", "diagnostic_sequence_id", "active_frequency_hz", "target_mode"}
    previous_timestamp = None
    previous_sequence = None
    for index, entry in enumerate(entries):
        if not required.issubset(entry):
            errors.append(f"phase history[{index}]: required fields missing")
            continue
        timestamp = entry.get("timestamp_ms")
        sequence = entry.get("diagnostic_sequence_id")
        if not isinstance(timestamp, (int, float)) or not isinstance(sequence, (int, float)):
            errors.append(f"phase history[{index}]: timestamp/sequence must be numeric")
            continue
        if previous_timestamp is not None and timestamp < previous_timestamp:
            errors.append("phase history: timestamps are not monotonic")
        if previous_sequence is not None and sequence < previous_sequence:
            errors.append("phase history: diagnostic sequence IDs are not monotonic")
        previous_timestamp = timestamp
        previous_sequence = sequence
    return errors


def build_flightdeck_snapshot(
    renderer_state: Mapping[str, Any],
    *,
    phase_snapshot: Mapping[str, Any] | None,
    device_state: Mapping[str, Any],
    hardware_identity: Mapping[str, Any],
    created_at: datetime | None = None,
    git_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one ordinary, non-authoritative diagnostic JSON object."""

    created = created_at or datetime.now(timezone.utc)
    provenance = dict(git_provenance) if git_provenance is not None else {
        "git_commit": None,
        "tracked_tree_clean": None,
        "basis": "not_available",
        "captured_at": None,
        "tracked_tree_clean_scope": None,
        "warning": "Git provenance was not captured at process start",
    }
    commit = provenance.get("git_commit")
    renderer = copy.deepcopy(dict(renderer_state))
    raw = _raw_excerpt(phase_snapshot)
    warnings = list(renderer.pop("warnings", []) or [])
    if not raw["complete_requested_duration"]:
        warnings.append("insufficient raw history")
    if provenance.get("warning"):
        warnings.append(str(provenance["warning"]))

    identity = dict(renderer.pop("identity", {}) or {})
    identity.update({
        "git_commit": commit,
        "tracked_tree_clean": provenance.get("tracked_tree_clean"),
        "git_provenance_basis": provenance.get("basis", "not_available"),
        "git_provenance_captured_at": provenance.get("captured_at"),
        "tracked_tree_clean_scope": provenance.get("tracked_tree_clean_scope"),
        "git_provenance_warning": provenance.get("warning"),
        "software_version": SOFTWARE_VERSION,
        "brainflow_version": hardware_identity.get("brainflow_version"),
        "board_device_mode": (device_state.get("eeg") or {}).get("selected_mode"),
        "hardware_identifier": (device_state.get("eeg") or {}).get("hardware_identifier"),
        "board_family": hardware_identity.get("board_family"),
    })

    section_capture_metadata = dict(renderer.pop("section_capture_metadata", {}) or {})
    section_capture_metadata["raw_eeg_excerpt"] = {
        "captured_at": raw["captured_at"],
        "end_sample_index": raw["sample_end_index"],
        "diagnostic_sequence_id": raw["diagnostic_sequence_id"],
        "stream_generation": raw["stream_generation"],
        "sample_index_interval": raw["sample_index_interval"],
    }
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_created_at": created.isoformat().replace("+00:00", "Z"),
        "capture_timing": {
            "strategy": "per_section_capture_metadata",
            "snapshot_created_at_is_export_time": True,
            "sections_are_not_atomic": True,
            "sections": section_capture_metadata,
        },
        "purpose": PURPOSE,
        "scientific_authority": False,
        "allowed_uses": [
            "debugging",
            "investigator/reviewer communication",
            "operational logs",
            "exploratory inspection",
        ],
        "prohibited_authority": [
            "Main scientific input",
            "accepted Run authority",
            "QC authority",
            "technical-validation approval",
            "report authority",
        ],
        "summary": {
            "history_window_s": 60,
            "raw_excerpt_requested_s": 2.0,
            "raw_excerpt_rows": raw["row_count"],
            "diagnostic_only": True,
        },
        "identity_environment": identity,
        "device_state": copy.deepcopy(dict(device_state)),
        "current_flightdeck_state": renderer.pop("current_flightdeck_state", {}),
        "live_stream": renderer.pop("live_stream", {}),
        "diagnostic_histories": renderer.pop("diagnostic_histories", {}),
        "fft_spectrum": renderer.pop("fft_spectrum", {}),
        "whole_head_spectrogram": renderer.pop("whole_head_spectrogram", {}),
        "phase_vector": renderer.pop("phase_vector", {}),
        "cartesian_coherent_waveform": renderer.pop("cartesian_coherent_waveform", {}),
        "raw_fold": renderer.pop("raw_fold", {}),
        "cycle_component": renderer.pop("cycle_component", {}),
        "channel_values": renderer.pop("channel_values", {}),
        "locked_mains_frequency_hz": renderer.pop("locked_mains_frequency_hz", None),
        "predicted_alias_targets": renderer.pop("predicted_alias_targets", {}),
        "display_order": renderer.pop("display_order", {}),
        "alias_separation_hz": renderer.pop("alias_separation_hz", None),
        "observed_25hz_tracker_context": renderer.pop("observed_25hz_tracker_context", {}),
        "vr_headset": renderer.pop("vr_headset", {}),
        "raw_eeg_excerpt": raw,
        "calculation_provenance": _calculation_provenance(commit),
        "warnings": warnings,
        "unrecognized_renderer_fields": renderer,
    }
    integrity_errors = validate_snapshot_integrity(snapshot)
    snapshot["structural_integrity"] = {
        "valid": not integrity_errors,
        "errors": integrity_errors,
    }
    return snapshot
