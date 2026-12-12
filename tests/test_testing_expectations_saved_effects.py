"""The sign/pattern expectation reads the analysis's SAVED effects; it computes none of its own.

Regression for campaign C2: the check averaged per-epoch dB while the analysis takes the dB of
the mean power, so a check and the analysis it checks could disagree.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from eeg.analysis.components import build_component_registry
from eeg.analysis.scientific_policy import ELECTRODES
from eeg.testing.expectations import (
    _saved_effect_summaries,
    synthetic_expectation_policy,
)

pytestmark = pytest.mark.tier1


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _analysis(tmp_path: Path, *, effect_db=None, differences=None, maps=None) -> Path:
    """A minimal saved analysis directory: per-Run effects and per-channel effect maps."""

    policy = synthetic_expectation_policy()
    pattern_power = np.square(np.asarray(policy["expected_channel_pattern"], dtype=float))
    root = tmp_path / "analysis_x"
    order, rows = [], []
    for component in build_component_registry()["components"]:
        pathways = {}
        for stream in ("wireless", "sd"):
            key = (component["component_id"], stream)
            diffs = (differences or {}).get(key, [1.0] * 24)
            pathways[stream] = {
                "status": "complete",
                "evaluable": True,
                "differences_db": diffs,
                "mean_difference_db": float(np.mean(diffs)),
            }
            channel = (maps or {}).get(key, 10.0 * pattern_power)
            rows.append(np.asarray(channel, dtype=float))
            order.append(
                {
                    "component_id": component["component_id"],
                    "stream": stream,
                    "status": "evaluable",
                    "kind": "effect_refresh_minus_control",
                }
            )
        _write(
            root / "outputs" / "components" / component["component_id"] / "primary_run_level.v1.json",
            {"component_id": component["component_id"], "pathways": pathways},
        )
    figure = root / "figure_data"
    figure.mkdir(parents=True)
    np.save(figure / "spatial_topographies_effect_channel_values_db.npy", np.stack(rows))
    _write(
        figure / "spatial_topographies.v1.json",
        {
            "channel_order": list(ELECTRODES),
            "effect_map_order": order,
            "array_metadata": {
                "effect_channel_values_db": {
                    "path": "figure_data/spatial_topographies_effect_channel_values_db.npy"
                }
            },
        },
    )
    return root


def _summaries(root: Path) -> dict:
    components = build_component_registry()["components"]
    rows = _saved_effect_summaries(root, components, synthetic_expectation_policy())
    return {(row["component_id"], row["stream"]): row for row in rows}


def test_saved_positive_effects_and_aligned_maps_pass(tmp_path) -> None:
    rows = _summaries(_analysis(tmp_path))
    assert len(rows) == 24
    assert all(row["sign_pass"] and row["channel_pattern_pass"] for row in rows.values())


def test_summary_uses_the_saved_per_run_effects_not_a_recomputation(tmp_path) -> None:
    diffs = [0.3 if index % 2 else -0.1 for index in range(24)]
    key = ("condition_72_h1", "sd")
    row = _summaries(_analysis(tmp_path, differences={key: diffs}))[key]
    assert row["median_active_minus_control_db"] == pytest.approx(float(np.median(diffs)))
    assert row["positive_run_count"] == 12
    assert row["run_count"] == 24
    assert row["effect_source"] == "saved_analysis_primary_run_level"


def test_recoverable_component_with_negative_saved_median_fails_sign(tmp_path) -> None:
    key = ("condition_72_h1", "sd")  # a strongly recoverable component
    row = _summaries(_analysis(tmp_path, differences={key: [-1.0] * 24}))[key]
    assert row["recovery_class"] == "recoverable"
    assert row["sign_pass"] is False


def test_recoverable_component_with_unaligned_saved_map_fails_pattern(tmp_path) -> None:
    key = ("condition_72_h1", "sd")
    flipped = list(reversed(10.0 * np.square(np.asarray(synthetic_expectation_policy()["expected_channel_pattern"]))))
    row = _summaries(_analysis(tmp_path, maps={key: flipped}))[key]
    assert row["sign_pass"] is True
    assert row["channel_pattern_pass"] is False


def test_near_null_rows_keep_the_existing_floor(tmp_path) -> None:
    probe = _summaries(_analysis(tmp_path / "probe"))
    near = next(key for key, row in probe.items() if row["recovery_class"] == "near_transfer_null")
    ok = _summaries(_analysis(tmp_path / "ok", differences={near: [-0.2] * 24}))[near]
    bad = _summaries(_analysis(tmp_path / "bad", differences={near: [-0.3] * 24}))[near]
    assert ok["sign_pass"] is True and ok["channel_pattern_pass"] is True
    assert bad["sign_pass"] is False


def test_missing_saved_effects_raise_rather_than_fall_back(tmp_path) -> None:
    root = _analysis(tmp_path)
    (root / "figure_data" / "spatial_topographies.v1.json").unlink()
    with pytest.raises(FileNotFoundError):
        _summaries(root)


def test_unevaluable_recording_fails_only_a_recoverable_component(tmp_path) -> None:
    root = _analysis(tmp_path)
    probe = _summaries(root)
    strong = next(k for k, r in probe.items() if r["recovery_class"] == "recoverable")
    weak = next(k for k, r in probe.items() if r["recovery_class"] == "near_transfer_null")
    for component_id, stream in (strong, weak):
        path = root / "outputs" / "components" / component_id / "primary_run_level.v1.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["pathways"][stream] = {"status": "not_evaluable", "evaluable": False}
        path.write_text(json.dumps(data), encoding="utf-8")
    rows = _summaries(root)
    assert rows[strong]["sign_pass"] is False
    assert rows[weak]["sign_pass"] is True
