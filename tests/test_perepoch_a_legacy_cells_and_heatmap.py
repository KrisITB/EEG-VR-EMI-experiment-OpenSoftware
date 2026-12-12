"""D-96: B follow-on -- the legacy 20/35 Hz Run cells and the per-epoch heatmap leave out
the SD epoch D-96 calls "not evaluable".

Decisions (human researcher, via the PM, issue #588 comment 6858445414): "fix it if it can be
done in parallel with other fixes" (the legacy file) and "as above" (the heatmap). Heatmap
display rule (the PM's): a slot where a Run lost that SD epoch averages the Runs that have it
and shows the count; it is drawn when at least 12 of the 24 Runs have it.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from eeg.analysis.contracts import AnalysisError
from eeg.analysis.run_features import (
    ANALYSIS_READY_PIPELINES,
    LEGACY_RUN_CELL_FLOOR_NOT_MET,
    LEGACY_RUN_CELL_SCHEMA,
    LEGACY_RUN_CELLS_FILENAME,
    LEGACY_RUN_CELLS_KEY,
    SD_RUN_SPECTRUM_EXCLUSION_KEY,
    build_legacy_run_cells,
    legacy_run_cells_manifest_block,
    sd_run_spectrum_exclusion,
    verify_legacy_run_cells,
)
from eeg.analysis.scientific_inputs import (
    HEATMAP_MINIMUM_CONTRIBUTING_RUNS,
    prepare_scientific_inputs,
)
from tests.test_d96_scientific_inputs import _build

CONDITIONS = (72, 80, 90, 120)
WIRELESS, SD = 0, 1  # saved feature stream order
COND_80 = 1


def _epochs(lost: set[int] = frozenset()) -> list[dict]:
    return [
        {
            "sequence_index": index,
            "condition_hz": CONDITIONS[index % 4],
            "sd": {"sd_evaluability": "not_evaluable_on_sd" if index in lost else "evaluable"},
        }
        for index in range(96)
    ]


def _members(condition: int) -> list[int]:
    return [index for index in range(96) if CONDITIONS[index % 4] == condition]


def _ready_power() -> tuple[np.ndarray, np.ndarray]:
    """Epoch k carries target power k+1 on every channel, both streams and both targets."""

    power = np.empty((96, 2, len(ANALYSIS_READY_PIPELINES), 2, 16), dtype="<f8")
    power[:] = (np.arange(96, dtype="<f8") + 1.0)[:, None, None, None, None]
    available = np.ones((96, 2, len(ANALYSIS_READY_PIPELINES), 2), dtype="u1")
    return power, available


def _cells(lost: set[int] = frozenset(), available=None) -> list[dict]:
    power, default_available = _ready_power()
    epochs = _epochs(lost)
    return build_legacy_run_cells(
        epochs,
        power,
        default_available if available is None else available,
        sd_run_spectrum_exclusion(epochs),
    )


def _cell(cells: list[dict], stream: str, condition: int, target: float = 20.0) -> dict:
    return next(
        row for row in cells
        if row["stream"] == stream and row["condition_hz"] == condition and row["target_hz"] == target
    )


# --- item 1: the legacy 20/35 Hz Run cells -------------------------------------------------------------------------


def test_a_legacy_sd_cell_with_a_lost_epoch_is_the_mean_of_the_23():
    cells = _cells({5})
    cell = _cell(cells, "sd", 80)
    kept = [index + 1.0 for index in _members(80) if index != 5]
    assert cell["schema_version"] == LEGACY_RUN_CELL_SCHEMA
    assert cell["status"] == "complete"
    assert cell["included_epoch_count"] == 23 and cell["planned_epoch_count"] == 24
    assert cell["excluded_sequence_indices"] == [5] and cell["excluded_epoch_count"] == 1
    assert cell["linear_power_uv2"] == pytest.approx(np.mean(kept))
    assert cell["power_db"] == pytest.approx(10.0 * np.log10(np.mean(kept)))
    assert cell["linear_power_uv2"] != pytest.approx(np.mean([i + 1.0 for i in _members(80)]))


def test_the_live_cells_and_other_sd_conditions_keep_all_24():
    cells = _cells({5})
    live = _cell(cells, "wireless", 80)
    assert live["included_epoch_count"] == 24 and live["excluded_sequence_indices"] == []
    assert live["linear_power_uv2"] == pytest.approx(np.mean([i + 1.0 for i in _members(80)]))
    for condition in (72, 90, 120):
        cell = _cell(cells, "sd", condition, 35.0)
        assert cell["status"] == "complete" and cell["included_epoch_count"] == 24
        assert cell["excluded_epoch_count"] == 0


def test_without_a_lost_epoch_the_legacy_cells_are_unchanged():
    for cell in _cells():
        expected = np.mean([i + 1.0 for i in _members(cell["condition_hz"])])
        assert cell["status"] == "complete" and cell["included_epoch_count"] == 24
        assert cell["linear_power_uv2"] == pytest.approx(expected)


def test_a_legacy_sd_cell_over_the_d96_floor_has_no_value():
    cells = _cells({1, 5})  # both 80 Hz
    cell = _cell(cells, "sd", 80)
    assert cell["status"] == LEGACY_RUN_CELL_FLOOR_NOT_MET
    assert cell["linear_power_uv2"] is None and cell["power_db"] is None
    assert cell["excluded_sequence_indices"] == [1, 5]
    assert _cell(cells, "wireless", 80)["status"] == "complete"


def test_a_legacy_sd_cell_short_for_another_reason_has_no_value():
    _power, available = _ready_power()
    available[9, SD] = 0  # an 80 Hz epoch, not a D-96 loss
    cell = _cell(_cells(available=available), "sd", 80)
    assert cell["status"] == "unavailable_primary_epoch_response"
    assert cell["linear_power_uv2"] is None and cell["included_epoch_count"] == 23


def _publication(tmp_path: Path, lost: set[int]) -> tuple[Path, dict]:
    epochs = _epochs(lost)
    block = sd_run_spectrum_exclusion(epochs)
    power, available = _ready_power()
    cells = build_legacy_run_cells(epochs, power, available, block)
    root = tmp_path / "features"
    root.mkdir()
    (root / LEGACY_RUN_CELLS_FILENAME).write_text(
        "".join(json.dumps(row) + "\n" for row in cells), encoding="utf-8"
    )
    manifest = {
        SD_RUN_SPECTRUM_EXCLUSION_KEY: block,
        LEGACY_RUN_CELLS_KEY: legacy_run_cells_manifest_block(),
    }
    return root, manifest


def test_saved_legacy_cells_verify_against_the_manifest_record(tmp_path):
    root, manifest = _publication(tmp_path, {5})
    verify_legacy_run_cells(root, manifest)
    assert manifest[LEGACY_RUN_CELLS_KEY]["sd_exclusion_record"] == SD_RUN_SPECTRUM_EXCLUSION_KEY


def _rewrite(root: Path, change) -> None:
    path = root / LEGACY_RUN_CELLS_FILENAME
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    change(rows)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _sd80(rows):
    return next(r for r in rows if r["stream"] == "sd" and r["condition_hz"] == 80 and r["target_hz"] == 20.0)


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: _sd80(rows).update(excluded_sequence_indices=[], excluded_epoch_count=0),
        lambda rows: _sd80(rows).update(included_epoch_count=24),
        lambda rows: _sd80(rows).update(schema_version="direct_run_cell.v1"),
        lambda rows: rows.pop(),
    ],
)
def test_legacy_cells_that_disagree_with_the_record_are_refused(tmp_path, change):
    root, manifest = _publication(tmp_path, {5})
    _rewrite(root, change)
    with pytest.raises(AnalysisError) as raised:
        verify_legacy_run_cells(root, manifest)
    assert raised.value.code == "existing_analysis_corrupt"


def test_old_24_epoch_legacy_cells_are_refused_once_the_manifest_carries_the_record(tmp_path):
    # Cells that averaged the not-evaluable epoch (the pre-follow-on build) cannot pass.
    root, manifest = _publication(tmp_path, set())
    manifest[SD_RUN_SPECTRUM_EXCLUSION_KEY] = sd_run_spectrum_exclusion(_epochs({5}))
    with pytest.raises(AnalysisError):
        verify_legacy_run_cells(root, manifest)


def test_features_without_the_legacy_record_are_not_reused():
    # build_run_features reuses a saved publication only when it carries the run_cells record,
    # so v3 features saved before this follow-on are rebuilt (feature config id unchanged).
    source = (Path(__file__).resolve().parent.parent / "eeg/analysis/run_features.py").read_text(encoding="utf-8")
    assert "LEGACY_RUN_CELLS_KEY\n            ) == legacy_run_cells_manifest_block()" in source


def test_the_research_export_carries_the_23_epoch_cell_and_its_counts(tmp_path):
    from eeg.research_export.csv_tables import CORE_TABLE_HEADERS, build_tables
    from eeg.research_export.independent_use import _numeric_column
    from eeg.research_export.spss import _type

    root, _manifest = _publication(tmp_path, {5})
    source = {
        "source_kind": "run_feature", "publication_id": "run_feature:abcdef0123456789",
        "manifest": {"run_id": "run_001", "allocation_slot_ref": "experiment1.v1-run-01"},
        "root": root, "manifest_path": str(root / "run_features_manifest.json"),
        "inventory": {"artifacts": []}, "scientific_purpose": "PIPELINE_TEST",
    }
    core, _stats = build_tables([source])
    assert "excluded_epoch_count" in CORE_TABLE_HEADERS["run_condition_cells_long.csv"]
    long_row = next(
        r for r in core["run_condition_cells_long.csv"]
        if r["stream"] == "sd" and r["condition_hz"] == 80 and r["target_hz"] == 20.0
    )
    assert long_row["included_epoch_count"] == 23 and long_row["excluded_epoch_count"] == 1
    assert long_row["status"] == "complete" and long_row["power_db"] is not None
    wide = core["run_level_wide.csv"][0]
    assert wide["p_sd_standard_clean_c80_f20p0_db"] == long_row["power_db"]
    assert wide["n_sd_standard_clean_c80_f20p0_epochs"] == 23
    assert wide["n_wireless_standard_clean_c80_f20p0_epochs"] == 24
    assert "n_sd_standard_clean_c80_f20p0_epochs" in CORE_TABLE_HEADERS["run_level_wide.csv"]
    assert _numeric_column("n_sd_standard_clean_c80_f20p0_epochs")
    assert _numeric_column("excluded_epoch_count")
    assert _type("n_sd_standard_clean_c80_f20p0_epochs").startswith("F")


# --- item 2: the per-epoch heatmap ---------------------------------------------------------------------------------

SCI_SD, SCI_WIRELESS = 0, 1  # scientific stream order


def test_the_heatmap_threshold_is_12_of_24():
    assert HEATMAP_MINIMUM_CONTRIBUTING_RUNS == 12


def test_a_heatmap_sd_slot_skips_the_run_that_lost_it_and_counts_23(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}})
    result = prepare_scientific_inputs(features)
    counts = result["epoch_frequency_heatmap_run_count"]
    available = result["epoch_frequency_heatmap_availability"]
    heatmap = result["epoch_frequency_heatmap_db"]
    assert np.all(counts[SCI_SD, 5, :] == 23)
    assert np.all(available[SCI_SD, 5, :] == 1) and np.all(np.isfinite(heatmap[SCI_SD, 5, :]))
    other = [slot for slot in range(96) if slot != 5]
    assert np.all(counts[SCI_SD, other, :] == 24)
    # The live stream keeps all 24 Runs at that slot (centres up to 62 Hz).
    assert np.all(counts[SCI_WIRELESS, 5, :63] == 24)


def test_a_heatmap_slot_with_fewer_than_12_runs_is_not_drawn(monkeypatch, tmp_path):
    lost = {run: {5} for run in range(1, 14)}  # 13 Runs lose SD epoch 5 -> 11 contribute
    features = _build(monkeypatch, tmp_path, lost_by_run=lost)
    result = prepare_scientific_inputs(features)
    assert np.all(result["epoch_frequency_heatmap_run_count"][SCI_SD, 5, :] == 11)
    assert np.all(result["epoch_frequency_heatmap_availability"][SCI_SD, 5, :] == 0)
    assert np.all(np.isnan(result["epoch_frequency_heatmap_db"][SCI_SD, 5, :]))


def test_a_heatmap_slot_with_exactly_12_runs_is_drawn(monkeypatch, tmp_path):
    lost = {run: {5} for run in range(1, 13)}
    features = _build(monkeypatch, tmp_path, lost_by_run=lost)
    result = prepare_scientific_inputs(features)
    assert np.all(result["epoch_frequency_heatmap_run_count"][SCI_SD, 5, :] == 12)
    assert np.all(result["epoch_frequency_heatmap_availability"][SCI_SD, 5, :] == 1)


def test_the_heatmap_policy_records_the_rule():
    from eeg.analysis import scientific_policy as sp

    policy = sp.scientific_analysis_policy()["report_visualizations"]["epoch_frequency_heatmap"]
    assert policy["policy_id"] == "experiment1_epoch_frequency_heatmap.v2"
    assert policy["minimum_contributing_runs"] == HEATMAP_MINIMUM_CONTRIBUTING_RUNS
    assert policy["contributing_run_count_shown"] is True
    ordinary = sp.ordinary_scientific_analysis_policy()["report_visualizations"]["epoch_frequency_heatmap"]
    assert ordinary == policy
    # Earlier policy versions keep their content (v5's digest is pinned elsewhere).
    frozen = sp.scientific_analysis_policy_v5()["report_visualizations"]["epoch_frequency_heatmap"]
    assert frozen["policy_id"] == "experiment1_epoch_frequency_heatmap.v1"
    assert "minimum_contributing_runs" not in frozen


def _heatmap_authority(tmp_path: Path, counts: np.ndarray | None) -> dict:
    db = np.zeros((2, 96, 66), dtype="<f8")
    db[1, :, 63:] = np.nan
    descriptor = {
        "schema_version": "experiment1_epoch_frequency_heatmap.v1",
        "stream_order": ["sd", "wireless"], "epoch_position_count": 96, "frequency_center_count": 66,
    }
    (tmp_path / "d.json").write_text(json.dumps(descriptor), encoding="utf-8")
    np.save(tmp_path / "db.npy", db)
    artifacts = {
        "visualizations/epoch_frequency_heatmap.v1.json": {"path": tmp_path / "d.json"},
        "visualizations/epoch_frequency_heatmap_db.f64.npy": {"path": tmp_path / "db.npy"},
    }
    if counts is not None:
        np.save(tmp_path / "n.npy", counts.astype("<i2"))
        artifacts["visualizations/epoch_frequency_heatmap_run_count.i16.npy"] = {"path": tmp_path / "n.npy"}
    return {"artifacts": artifacts, "manifest": {"analysis_id": "analysis_test"}}


def test_the_heatmap_svg_shows_n23_for_a_reduced_slot(tmp_path):
    from eeg.reports.svg import build_epoch_frequency_heatmap_charts, heatmap_chart_slot_run_counts

    counts = np.full((2, 96, 66), 24, dtype="<i2")
    counts[0, 5, :] = 23
    charts = {model["chart_id"]: (model, svg) for model, svg in build_epoch_frequency_heatmap_charts(_heatmap_authority(tmp_path, counts))}
    sd_model, sd_svg = charts["sd_epoch_frequency_heatmap"]
    assert heatmap_chart_slot_run_counts(sd_model)[5] == 23
    assert heatmap_chart_slot_run_counts(sd_model)[4] == 24
    assert 'data-slot-run-count="23">n=23<' in sd_svg
    assert "position 6: n=23" in sd_svg
    live_model, live_svg = charts["wireless_epoch_frequency_heatmap"]
    assert set(heatmap_chart_slot_run_counts(live_model)) == {24}
    assert "data-slot-run-count" not in live_svg


def test_a_saved_heatmap_without_the_count_renders_as_before(tmp_path):
    from eeg.reports.svg import build_epoch_frequency_heatmap_charts, heatmap_chart_slot_run_counts

    for model, svg in build_epoch_frequency_heatmap_charts(_heatmap_authority(tmp_path, None)):
        assert heatmap_chart_slot_run_counts(model) is None
        assert "data-slot-run-count" not in svg


def test_the_sd_heatmap_caption_states_the_count_rule():
    from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
    from eeg.reports.policies import report_policy

    spec = report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"]["epoch_frequency_heatmaps"]["sd"]
    method = spec["caption"]["method"]
    assert "n=23" in method and "at least 12 Runs" in method


def test_a_reduced_heatmap_slot_renders_through_full_report_validation(tmp_path):
    """A saved count with an n=23 SD slot passes the whole ordinary report build and validation."""

    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
    from tests.test_wave3a_reporting_provenance import _write_json, seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    counts = np.full((2, 96, 66), 24, dtype="<i2")
    counts[0, 5, :] = 23
    count_path = analysis / "figure_data" / "epoch_frequency_heatmap_run_count.i16.npy"
    np.save(count_path, counts, allow_pickle=False)
    manifest_path = analysis / "analysis_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["output_files"].append(
        {"role": count_path.stem, "relative_path": count_path.relative_to(analysis).as_posix()}
    )
    _write_json(manifest_path, manifest)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    html = (Path(result.path) / "report.html").read_text(encoding="utf-8")
    assert "n=23" in html
    assert "position 6: n=23" in html


def test_a_report_without_the_saved_count_still_builds(tmp_path):
    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    html = (Path(result.path) / "report.html").read_text(encoding="utf-8")
    assert "data-slot-run-count" not in html


def _planned(authority: dict, count: int) -> dict:
    return {**authority, "states": {"run_count": count}}


def test_a_complete_8_run_heatmap_is_not_labelled_reduced(tmp_path):
    from eeg.reports.svg import build_epoch_frequency_heatmap_charts, heatmap_chart_slot_run_counts

    counts = np.full((2, 96, 66), 8, dtype="<i2")
    authority = _planned(_heatmap_authority(tmp_path, counts), 8)
    for model, svg in build_epoch_frequency_heatmap_charts(authority):
        assert "data-slot-run-count" not in svg
        assert "data-reduced-run-count" not in svg
        assert "fewer than" not in svg
        assert set(heatmap_chart_slot_run_counts(model)) == {8}
        traced = [d for d in model["data"] if d["field_id"].endswith("contributing_run_count")][0]
        assert traced["display_formatted_value"] == "all drawn positions: n=8"


def test_a_slot_short_of_the_planned_count_is_labelled_with_the_planned_count(tmp_path):
    from eeg.reports.svg import build_epoch_frequency_heatmap_charts

    counts = np.full((2, 96, 66), 8, dtype="<i2")
    counts[0, 5, :] = 7
    authority = _planned(_heatmap_authority(tmp_path, counts), 8)
    charts = {m["chart_id"]: (m, s) for m, s in build_epoch_frequency_heatmap_charts(authority)}
    _, sd_svg = charts["sd_epoch_frequency_heatmap"]
    assert 'data-slot-run-count="7">n=7<' in sd_svg
    assert "fewer than 8 Runs" in sd_svg and "fewer than 24" not in sd_svg
    _, live_svg = charts["wireless_epoch_frequency_heatmap"]
    assert "data-slot-run-count" not in live_svg


def test_a_24_run_heatmap_reads_as_before(tmp_path):
    from eeg.reports.svg import build_epoch_frequency_heatmap_charts

    counts = np.full((2, 96, 66), 24, dtype="<i2")
    counts[0, 5, :] = 23
    charts = {m["chart_id"]: (m, s) for m, s in build_epoch_frequency_heatmap_charts(_planned(_heatmap_authority(tmp_path, counts), 24))}
    assert "fewer than 24 Runs" in charts["sd_epoch_frequency_heatmap"][1]
    traced = [d for d in charts["wireless_epoch_frequency_heatmap"][0]["data"] if d["field_id"].endswith("contributing_run_count")][0]
    assert traced["display_formatted_value"] == "all drawn positions: n=24"
