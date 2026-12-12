"""Canonical Phase 7B policy snapshots and digests."""

from __future__ import annotations

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.study_state import METHODOLOGY_FILE, METHODOLOGY_VERSION

from .components import build_component_registry
from .processing import processing_policy
from .spectral import welch_policy


def run_feature_policy_snapshot() -> dict:
    value = {
        "schema_version": "phase7b_run_feature_policy_snapshot.v2",
        # The preregistration, by file and version only (pm154: no text digest,
        # so editing the text never moves this snapshot's digest).
        "methodology_authority": {
            "file": METHODOLOGY_FILE,
            "version": METHODOLOGY_VERSION,
            "status": "active_pre_freeze",
            "text_digest": "not_bound_recorded_in_freeze_record",
        },
        "processing": processing_policy(),
        "welch": {"125": welch_policy(125), "250": welch_policy(250)},
        "component_control_registry": build_component_registry(),
        "full_spectrum": {
            "policy_id": "experiment1_full_spectrum_arrays.v1",
            "frequency_spacing_hz": 0.25,
            "common_frequency_vector_hz": {
                "start": 0.0,
                "stop": 125.0,
                "count": 501,
            },
            "path_nyquist_hz": {"wireless": 62.5, "sd": 125.0},
            "above_path_nyquist_representation": "nan_with_zero_availability_mask",
            "epoch_array_dimensions": [
                "epoch", "stream", "pipeline", "channel", "frequency"
            ],
            "run_array_dimensions": [
                "stream", "pipeline", "condition", "channel", "frequency"
            ],
            "run_aggregation": "arithmetic_mean_of_available_epoch_linear_psd",
            "run_db_conversion": "10log10_after_linear_epoch_mean",
            "reference_units": "1_microvolt_squared_per_hz",
        },
        "target_power": {
            "policy_id": "experiment1_h1_h3_path_aligned_targets.v1",
            "targets": "component_registry_alias_by_sampling_path",
            "half_width_hz": 0.5,
            "density_units": "microvolts_squared_per_hz", "output_units": "microvolts_squared",
            "cell_geometry": "adjacent_frequency_midpoints",
            "integration": "density_times_geometric_overlap_width",
            "source": "same_frozen_epoch_psd_array",
        },
        "whole_head": {
            "policy_id": "phase7b_whole_head_all_16_linear_then_db.v1",
            "required_channels": [f"CH{index}" for index in range(1, 17)],
            "aggregation": "arithmetic_mean_linear_microvolts_squared_then_10log10",
            "reference_microvolts_squared": 1.0,
            "repair_allowed": False,
        },
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value
