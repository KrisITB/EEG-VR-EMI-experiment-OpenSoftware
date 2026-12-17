from __future__ import annotations

import copy
import json
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.flightdeck_snapshot import (
    PURPOSE,
    SCHEMA_VERSION,
    build_flightdeck_snapshot,
    capture_process_git_provenance,
    snapshot_filename,
    validate_snapshot_integrity,
)
from eeg.routes_flightdeck_snapshot import register_flightdeck_snapshot_routes


def _renderer_state() -> dict:
    return {
        "identity": {
            "sample_rate_hz": 125,
            "channel_labels": [f"CH{index:02d}" for index in range(1, 17)],
            "stream_generation": 4,
            "current_end_sample_index": 8975,
        },
        "current_flightdeck_state": {"fft_scale": "linear", "phase_focus_hz": 50},
        "live_stream": {"renderer_series": [{"label": "CH1", "values": [[1, 2.5]]}]},
        "diagnostic_histories": {
            "duration_s": 60,
            "tracker_25_50": [{"timestamp_ms": 1000, "trackers": {"25": {"state": "LOCKED"}}}],
        },
        "fft_spectrum": {
            "frequency_hz": [0.0, 0.25, 0.5],
            "whole_head_values": [1.0, 2.0, 3.0],
            "contributing_channel_count": 16,
            "per_channel": [{
                "channel": 1,
                "frequency_hz": [0.0, 0.25, 0.5],
                "values": [0.5, 1.0, 1.5],
            }],
        },
        "whole_head_spectrogram": {
            "time_coordinate_s": [-0.1, 0.0],
            "frequency_hz": [0.0, 0.25],
            "value_matrix": [[1.0, 2.0], [3.0, 4.0]],
        },
        "phase_vector": {
            "active_frequency_hz": 50.0,
            "channels": [{"channel": 1, "phase_deg": -72.0, "amplitude_uv": 5.0}],
            "groups": {"Daisy": {"equivalent_signed_delay_ms": 4.0}},
            "recent_group_phase_history": {"entries": [
                {
                    "timestamp_ms": 1000,
                    "diagnostic_sequence_id": 10,
                    "active_frequency_hz": 50.0,
                    "target_mode": "nominal",
                },
                {
                    "timestamp_ms": 1200,
                    "diagnostic_sequence_id": 11,
                    "active_frequency_hz": 50.0,
                    "target_mode": "nominal",
                },
            ]},
        },
        "cartesian_coherent_waveform": {
            "series": [{
                "label": "Cyton",
                "time_ms": [0.0, 1.0],
                "waveform": [1.0, 0.95],
            }],
        },
        "raw_fold": {"sample_indices": [8998, 8999], "points_are_measurements": True},
        "cycle_component": {"cycle_span": 1, "sampled_canvas_points_exported": False},
        "channel_values": {"values": [{"channel": 1, "value": 3.5}]},
        "vr_headset": {"connected": True, "current_refresh_rate_hz": 90},
        "warnings": ["tracker not locked"],
        "section_capture_metadata": {
            name: {
                "captured_at": "2026-08-11T12:34:55Z",
                "end_sample_index": 8975,
                "diagnostic_sequence_id": 9,
            }
            for name in (
                "identity_environment",
                "current_flightdeck_state",
                "live_stream",
                "diagnostic_histories",
                "fft_spectrum",
                "whole_head_spectrogram",
                "phase_vector",
                "cartesian_coherent_waveform",
                "raw_fold",
                "cycle_component",
                "channel_values",
                "vr_headset",
            )
        },
    }


def _phase_snapshot(row_count: int = 250) -> dict:
    start = 8750
    return {
        "sample_rate_hz": 125,
        "stream_generation": 4,
        "diagnostic_sequence_id": 10,
        "created_at_unix_s": 1786451695.0,
        "raw_excerpt": {
            "sample_rate_hz": 125,
            "sample_start_index": start,
            "sample_end_index": start + row_count,
            "sample_indices": list(range(start, start + row_count)),
            "channel_labels": [f"CH{index:02d}" for index in range(1, 17)],
            "rows_uv": [
                [row * 1000.0 + channel for channel in range(16)]
                for row in range(row_count)
            ],
            "signal_source": "dashboard_data_raw_pre_notch_uv",
            "signal_filter": "raw_pre_notch",
        },
    }


def _git_provenance(*, commit: str | None = "abc123", clean: bool | None = True, warning=None):
    return {
        "git_commit": commit,
        "tracked_tree_clean": clean,
        "captured_at": "2026-08-11T12:00:00Z",
        "basis": "process_start",
        "tracked_tree_clean_scope": "tracked source tree excluding protected evidence/workspace paths",
        "warning": warning,
    }


def test_process_git_provenance_clean_dirty_and_failure_contracts():
    def clean_runner(command, **_kwargs):
        stdout = "abc123\n" if command[1:3] == ["rev-parse", "HEAD"] else ""
        return SimpleNamespace(stdout=stdout)

    clean = capture_process_git_provenance(command_runner=clean_runner)
    assert clean["git_commit"] == "abc123"
    assert clean["tracked_tree_clean"] is True
    assert clean["basis"] == "process_start"
    assert clean["warning"] is None

    def dirty_runner(command, **_kwargs):
        stdout = "abc123\n" if command[1:3] == ["rev-parse", "HEAD"] else " M static/example.js\n"
        return SimpleNamespace(stdout=stdout)

    dirty = capture_process_git_provenance(command_runner=dirty_runner)
    assert dirty["git_commit"] == "abc123"
    assert dirty["tracked_tree_clean"] is False
    assert "modifications" in dirty["warning"]
    dirty_snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=dirty,
    )
    assert dirty_snapshot["identity_environment"]["tracked_tree_clean"] is False

    def failing_runner(_command, **_kwargs):
        raise subprocess.CalledProcessError(128, "git")

    unavailable = capture_process_git_provenance(command_runner=failing_runner)
    assert unavailable["git_commit"] is None
    assert unavailable["tracked_tree_clean"] is None
    assert "unavailable" in unavailable["warning"]
    unavailable_snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=unavailable,
    )
    assert unavailable_snapshot["identity_environment"]["git_commit"] is None
    assert unavailable_snapshot["identity_environment"]["tracked_tree_clean"] is None
    assert any("provenance unavailable" in warning for warning in unavailable_snapshot["warnings"])


def test_snapshot_identity_and_exact_renderer_models():
    renderer = _renderer_state()
    phase = _phase_snapshot()
    renderer_before = copy.deepcopy(renderer)
    phase_before = copy.deepcopy(phase)
    created = datetime(2026, 8, 11, 12, 34, 56, tzinfo=timezone.utc)

    snapshot = build_flightdeck_snapshot(
        renderer,
        phase_snapshot=phase,
        device_state={
            "schema_version": "device_state.v1",
            "eeg": {"selected_mode": "emulator", "hardware_identifier": "synthetic"},
            "vr": {"connected": True},
        },
        hardware_identity={"brainflow_version": "5.0", "board_family": "Cyton+Daisy"},
        created_at=created,
        git_provenance=_git_provenance(),
    )

    assert snapshot["schema_version"] == SCHEMA_VERSION
    assert snapshot["purpose"] == PURPOSE
    assert snapshot["scientific_authority"] is False
    assert snapshot["identity_environment"]["git_commit"] == "abc123"
    assert snapshot["identity_environment"]["tracked_tree_clean"] is True
    assert snapshot["identity_environment"]["git_provenance_basis"] == "process_start"
    assert snapshot["identity_environment"]["software_version"] == "1.0.1"
    assert snapshot["identity_environment"]["sample_rate_hz"] == 125
    assert len(snapshot["identity_environment"]["channel_labels"]) == 16
    assert snapshot["fft_spectrum"] == renderer["fft_spectrum"]
    assert snapshot["whole_head_spectrogram"] == renderer["whole_head_spectrogram"]
    assert snapshot["phase_vector"] == renderer["phase_vector"]
    assert snapshot["cartesian_coherent_waveform"] == renderer["cartesian_coherent_waveform"]
    assert snapshot_filename(created) == "eeg_flightdeck_snapshot_20260811_123456.json"
    assert renderer == renderer_before
    assert phase == phase_before


def test_per_section_capture_timing_exposes_non_atomic_sample_coordinates():
    snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )

    assert snapshot["capture_timing"]["strategy"] == "per_section_capture_metadata"
    assert snapshot["capture_timing"]["snapshot_created_at_is_export_time"] is True
    assert snapshot["capture_timing"]["sections_are_not_atomic"] is True
    sections = snapshot["capture_timing"]["sections"]
    expected_renderer_sections = {
        "identity_environment", "current_flightdeck_state", "live_stream",
        "diagnostic_histories", "fft_spectrum", "whole_head_spectrogram",
        "phase_vector", "cartesian_coherent_waveform", "raw_fold",
        "cycle_component", "channel_values", "vr_headset",
    }
    assert expected_renderer_sections.issubset(sections)
    assert sections["identity_environment"]["end_sample_index"] == 8975
    assert sections["raw_eeg_excerpt"]["end_sample_index"] == 9000
    assert snapshot["raw_eeg_excerpt"]["sample_indices"][-1] == 8999
    assert snapshot["raw_eeg_excerpt"]["sample_indices"][-1] == (
        sections["raw_eeg_excerpt"]["end_sample_index"] - 1
    )


def test_complete_snapshot_structural_integrity_and_cartesian_numeric_identity():
    renderer = _renderer_state()
    expected_cartesian = copy.deepcopy(renderer["cartesian_coherent_waveform"])
    snapshot = build_flightdeck_snapshot(
        renderer,
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )

    assert snapshot["cartesian_coherent_waveform"] == expected_cartesian
    assert validate_snapshot_integrity(snapshot) == []
    assert snapshot["structural_integrity"] == {"valid": True, "errors": []}

    malformed = copy.deepcopy(snapshot)
    malformed["cartesian_coherent_waveform"]["series"][0]["time_ms"].append(2.0)
    assert validate_snapshot_integrity(malformed) == [
        "cartesian_coherent_waveform.series[0]: coordinate/value length mismatch"
    ]


def test_dual_alias_snapshot_fields_preserve_target_specific_renderer_models():
    renderer = _renderer_state()
    renderer.update({
        "current_flightdeck_state": {
            "phase_focus_hz": 25,
            "phase_target_mode": "tracked",
        },
        "locked_mains_frequency_hz": 49.9,
        "display_order": {"left_identity": "H3", "right_identity": "H2"},
        "alias_separation_hz": 0.5,
        "observed_25hz_tracker_context": {
            "candidate_hz": 24.72,
            "locked_hz": 24.72,
            "state": "LOCKED",
            "prominence_db": 8.25,
        },
        "predicted_alias_targets": {
            "H2": {
                "identity": "H2",
                "frequency_hz": 25.2,
                "exact_target_frequency_hz": 25.2,
                "availability": "available",
                "groups": {"Cyton": {"coefficient": {"real_uv": 2.0, "imag_uv": 0.0}}},
                "channels": [{
                    "channel": 1, "phase_deg": 10.0, "amplitude_uv": 2.0,
                    "relative_target_power": 0.25, "display_alpha": 0.4375,
                }],
                "cartesian": {"series": [{
                    "label": "CH1", "time_ms": [0.0, 1.0], "waveform": [1.0, 0.9],
                }]},
            },
            "H3": {
                "identity": "H3",
                "frequency_hz": 24.7,
                "exact_target_frequency_hz": 24.7,
                "availability": "available",
                "groups": {"Cyton": {"coefficient": {"real_uv": 0.0, "imag_uv": 4.0}}},
                "channels": [{
                    "channel": 1, "phase_deg": 90.0, "amplitude_uv": 4.0,
                    "relative_target_power": 1.0, "display_alpha": 1.0,
                }],
                "cartesian": {"series": [{
                    "label": "CH1", "time_ms": [0.0, 1.0, 2.0], "waveform": [0.0, 1.0, 0.0],
                }]},
            },
        },
        "cartesian_coherent_waveform": {
            "dual_target": True,
            "targets": [
                {"identity": "H3", "series": [{"time_ms": [0.0], "waveform": [0.0]}]},
                {"identity": "H2", "series": [{"time_ms": [0.0], "waveform": [1.0]}]},
            ],
        },
    })

    snapshot = build_flightdeck_snapshot(
        renderer,
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )

    assert snapshot["schema_version"] == "eeg_flightdeck_snapshot.v1.2"
    assert snapshot["locked_mains_frequency_hz"] == 49.9
    assert snapshot["display_order"] == {"left_identity": "H3", "right_identity": "H2"}
    assert snapshot["alias_separation_hz"] == 0.5
    assert snapshot["predicted_alias_targets"] == renderer["predicted_alias_targets"]
    assert snapshot["predicted_alias_targets"]["H2"]["channels"] != snapshot["predicted_alias_targets"]["H3"]["channels"]
    assert snapshot["observed_25hz_tracker_context"]["prominence_db"] == 8.25
    assert snapshot["structural_integrity"] == {"valid": True, "errors": []}
    alias_provenance = [
        entry for entry in snapshot["calculation_provenance"]
        if entry["quantity"] in {"H2 predicted alias frequency", "H3 predicted alias frequency"}
    ]
    assert len(alias_provenance) == 2
    assert all(entry["source"] == "locked mains tracker" for entry in alias_provenance)
    assert all("alias_coordinate_hz" in entry["symbol"] for entry in alias_provenance)


def test_raw_excerpt_is_final_exact_two_seconds_without_interpolation():
    phase = _phase_snapshot()
    snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=phase,
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )
    excerpt = snapshot["raw_eeg_excerpt"]

    assert excerpt["raw_excerpt_duration_s"] == 2.0
    assert excerpt["sample_rate_hz"] == 125
    assert excerpt["row_count"] == 250
    assert excerpt["sample_indices"] == phase["raw_excerpt"]["sample_indices"]
    assert excerpt["values_uv"] == phase["raw_excerpt"]["rows_uv"]
    assert excerpt["decimated"] is False
    assert excerpt["interpolated"] is False
    assert excerpt["exact_unmodified_values"] is True


def test_short_raw_excerpt_is_explicit_and_provenance_is_compact():
    snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=_phase_snapshot(row_count=100),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )

    assert snapshot["raw_eeg_excerpt"]["row_count"] == 100
    assert snapshot["raw_eeg_excerpt"]["complete_requested_duration"] is False
    assert "insufficient raw history" in snapshot["warnings"]
    assert snapshot["calculation_provenance"]
    for entry in snapshot["calculation_provenance"]:
        assert entry["symbol"]
        assert not entry["source_file"].startswith(("/", "C:\\"))
        assert entry["git_commit"] == "abc123"
        assert entry["embedded_source_body"] is False
        assert "source_body" not in entry


def test_snapshot_builder_has_no_scientific_or_study_side_effect_contract():
    snapshot = build_flightdeck_snapshot(
        _renderer_state(),
        phase_snapshot=_phase_snapshot(),
        device_state={"eeg": {}, "vr": {}},
        hardware_identity={},
        git_provenance=_git_provenance(),
    )

    assert "Main scientific input" in snapshot["prohibited_authority"]
    assert "QC authority" in snapshot["prohibited_authority"]
    assert "seal" not in snapshot
    assert "registry" not in snapshot
    assert "content_addressed_id" not in snapshot
    assert snapshot["scientific_authority"] is False


def test_snapshot_endpoint_returns_json_download_without_mutating_state():
    class Stream:
        latest_phase_diagnostic_snapshot = _phase_snapshot()

    class Board:
        def hardware_identity(self):
            return {"brainflow_version": "5.0", "board_family": "Cyton+Daisy"}

    class State:
        stream = Stream()
        bfm = Board()
        scientific_state = {"runs": 24, "qc": "unchanged", "study": "unchanged"}

        def device_state_payload(self):
            return {"eeg": {"selected_mode": "emulator"}, "vr": {"connected": False}}

    state = State()
    before = copy.deepcopy(state.scientific_state)
    app = FastAPI()
    process_provenance = _git_provenance()
    register_flightdeck_snapshot_routes(app, state, git_provenance=process_provenance)
    process_provenance["git_commit"] = "later-repository-head"

    response = TestClient(app).post(
        "/api/diagnostics/eeg-flightdeck-snapshot",
        content=json.dumps(_renderer_state()),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["content-disposition"].startswith(
        'attachment; filename="eeg_flightdeck_snapshot_'
    )
    assert response.headers["content-disposition"].endswith('.json"')
    assert response.json()["purpose"] == PURPOSE
    assert response.json()["identity_environment"]["git_commit"] == "abc123"
    assert response.json()["identity_environment"]["tracked_tree_clean"] is True
    assert state.scientific_state == before
