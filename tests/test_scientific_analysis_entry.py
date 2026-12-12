from __future__ import annotations

from pathlib import Path

import numpy as np

from eeg.analysis.components import build_component_registry
from eeg.analysis.run_features import ORDINARY_RUN_FEATURE_SCHEMA, extraction_manifest_digest
from eeg.analysis.scientific_inputs import prepare_scientific_inputs
from tests.d98_fixture import d98_manifest_fields


def test_current_full_campaign_manifests_enter_scientific_analysis(monkeypatch, tmp_path) -> None:
    """Exercise the ordinary 24-Run authority projection used at campaign entry."""

    registry = build_component_registry()
    component_count = len(registry["components"])
    frequencies = np.arange(0.0, 125.25, 0.25, dtype="<f8")
    arrays = {
        "component_availability_mask": np.ones(
            (96, 2, 3, component_count), dtype="u1"
        ),
        "component_whole_head_power_db": np.zeros(
            (96, 2, 3, component_count), dtype="<f8"
        ),
        "component_target_power_uv2": np.ones(
            (96, 2, 3, component_count, 16), dtype="<f8"
        ),
        "frequency_hz": frequencies,
        "epoch_psd_uv2_per_hz": np.ones((96, 2, 3, 16, 501), dtype="<f8"),
        "epoch_psd_availability_mask": np.ones((96, 2, 3, 501), dtype="u1"),
        "run_psd_availability_mask": np.ones((2, 3, 4, 501), dtype="u1"),
        "run_psd_db": np.zeros((2, 3, 4, 16, 501), dtype="<f8"),
        "run_psd_linear_uv2_per_hz": np.ones(
            (2, 3, 4, 16, 501), dtype="<f8"
        ),
    }
    # D-79: the three data forms; raw (index 0) decides.
    pipelines = [
        "raw",
        "highpass_notch",
        "highpass_notch_lowpass40",
    ]
    conditions = [72, 80, 90, 120] * 24
    features = []
    verified_by_run = {}
    for number in range(1, 25):
        run_id = f"run_{number:03d}"
        attempt_id = "attempt_01"
        manifest = {
            "schema_version": ORDINARY_RUN_FEATURE_SCHEMA,
            "scientific_purpose": "PIPELINE_TEST",
            "allocation_slot_ref": f"experiment1.v1-run-{number:02d}",
            "run_id": run_id,
            "attempt_id": attempt_id,
            "dimensions": {
                "stream": ["wireless", "sd"],
                "pipeline": pipelines,
                "condition_hz": [72, 80, 90, 120],
                "component_id": [
                    row["component_id"] for row in registry["components"]
                ],
            },
            "component_registry_digest": registry["registry_digest"],
            "feature_configuration": {
                "id": "experiment1_continuous_full_10s_features_v3"
            },
            "source_run_extraction": {
                "extraction_id": (
                    f"{run_id}_{attempt_id}_experiment1_continuous_primary_v2"
                ),
            },
        }
        extraction_root = tmp_path / run_id
        extraction_root.mkdir()
        (extraction_root / "extraction_manifest.json").write_text("{}", encoding="utf-8")
        manifest["source_run_extraction"]["manifest_sha256"] = extraction_manifest_digest(extraction_root)
        root = Path("current-full-campaign") / run_id
        feature = {
            "run_feature_id": (
                f"{run_id}_{attempt_id}_experiment1_continuous_full_10s_features_v3"
            ),
            "path": root,
            "manifest": manifest,
            "source_epochs": [
                {"sequence_index": index, "condition_hz": condition, "sd": {"sd_evaluability": "evaluable"}}
                for index, condition in enumerate(conditions)
            ],
            "source_extraction": {"root": extraction_root, "manifest": {"sd_row_repairs": {"repairs": []}, **d98_manifest_fields()}},
            "feature_manifest_ref": (
                f"runs/{run_id}/run_features_manifest.json"
            ),
        }
        features.append(feature)
        verified_by_run[run_id] = {
            "root": root,
            "manifest": manifest,
            "arrays": arrays,
        }

    monkeypatch.setattr(
        "eeg.analysis.scientific_inputs.verify_ordinary_run_features",
        lambda _root, *, expected_run_id, **_kwargs: verified_by_run[expected_run_id],
    )
    monkeypatch.setattr(
        "eeg.analysis.scientific_inputs._json", lambda _path: registry
    )
    monkeypatch.setattr(
        "eeg.analysis.scientific_inputs._time_by_epoch",
        lambda _root, epochs: (
            {
                f"{_root.name}:epoch:{int(row['sequence_index']):02d}": float(
                    row["sequence_index"]
                )
                for row in epochs
            },
            {"status": "complete"},
        ),
    )

    result = prepare_scientific_inputs(features)

    assert len(result["ordered_authority"]) == 24
    for number, authority in enumerate(result["ordered_authority"], start=1):
        assert authority["run_id"] == f"run_{number:03d}"
        assert authority["attempt_id"] == "attempt_01"
        assert authority["feature_config_id"] == (
            "experiment1_continuous_full_10s_features_v3"
        )
        assert authority["source_extraction_id"].endswith(
            "experiment1_continuous_primary_v2"
        )
        assert "run_feature_seal_id" not in authority
        assert "run_feature_seal_digest" not in authority
