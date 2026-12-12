"""D-96 through prepare_scientific_inputs: the 23-epoch SD cell, the floor abort, fail-closed evidence."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from eeg.analysis.components import build_component_registry
from eeg.analysis.contracts import AnalysisError
from eeg.analysis.reporting_support import build_acquisition_qc_summary
from eeg.analysis.run_features import (
    ORDINARY_RUN_FEATURE_SCHEMA,
    extraction_manifest_digest,
    sd_run_spectrum_exclusion,
)
from eeg.analysis.scientific_inputs import prepare_scientific_inputs
from tests.d98_fixture import d98_manifest_fields


@pytest.fixture(autouse=True)
def _tables_unsplit(monkeypatch):
    """PM pm446: these tests read whole tables by id; splitting a wide table into parts is
    presentation only and is tested in tests/test_report_table_layout.py."""

    from eeg.reports import polish

    monkeypatch.setattr(polish, "SPLIT_WIDE_TABLES", False)

CONDITIONS = [72, 80, 90, 120]
REPAIR = {
    "chip": "cyton", "arm": "A", "line_number": 1234, "byte_offset": 160000, "counter": 7,
    "block_position": "first", "persisted_row_index": 1000, "repaired": True,
}


def _build(monkeypatch, tmp_path, *, placement_by_run=None, lost_by_run=None, repairs_by_run=None, drop_manifest_for=None, drop_field_for=None, stale_digest_for=None, spectrum_block_by_run=None):
    lost_by_run = lost_by_run or {}
    registry = build_component_registry()
    component_count = len(registry["components"])
    # SD stream (feature index 1): epoch k holds linear power k+1, so a dropped epoch changes the cell mean.
    linear = np.ones((96, 2, 3, component_count, 16), dtype="<f8")
    for epoch in range(96):
        linear[epoch, 1] = float(epoch + 1)
    arrays = {
        "component_availability_mask": np.ones((96, 2, 3, component_count), dtype="u1"),
        "component_whole_head_power_db": np.zeros((96, 2, 3, component_count), dtype="<f8"),
        "component_target_power_uv2": linear,
        "frequency_hz": np.arange(0.0, 125.25, 0.25, dtype="<f8"),
        "epoch_psd_uv2_per_hz": np.ones((96, 2, 3, 16, 501), dtype="<f8"),
        "epoch_psd_availability_mask": np.ones((96, 2, 3, 501), dtype="u1"),
        "run_psd_availability_mask": np.ones((2, 3, 4, 501), dtype="u1"),
        "run_psd_db": np.zeros((2, 3, 4, 16, 501), dtype="<f8"),
        "run_psd_linear_uv2_per_hz": np.ones((2, 3, 4, 16, 501), dtype="<f8"),
    }
    pipelines = ["raw", "highpass_notch", "highpass_notch_lowpass40"]
    conditions = CONDITIONS * 24
    features, verified = [], {}
    for number in range(1, 25):
        run_id = f"run_{number:03d}"
        manifest = {
            "schema_version": ORDINARY_RUN_FEATURE_SCHEMA, "scientific_purpose": "PIPELINE_TEST",
            "allocation_slot_ref": f"experiment1.v1-run-{number:02d}", "run_id": run_id, "attempt_id": "attempt_01",
            "dimensions": {"stream": ["wireless", "sd"], "pipeline": pipelines, "condition_hz": CONDITIONS,
                           "component_id": [row["component_id"] for row in registry["components"]]},
            "component_registry_digest": registry["registry_digest"],
            "feature_configuration": {"id": "experiment1_continuous_full_10s_features_v3"},
            "source_run_extraction": {"extraction_id": f"{run_id}_attempt_01_x"},
        }
        extraction_root = tmp_path / run_id
        extraction_root.mkdir(exist_ok=True)
        (extraction_root / "extraction_manifest.json").write_text(f'{{"run": {number}}}', encoding="utf-8")
        digest = extraction_manifest_digest(extraction_root)
        manifest["source_run_extraction"]["manifest_sha256"] = "0" * 64 if stale_digest_for == number else digest
        lost = set(lost_by_run.get(number, ()))
        epochs = []
        for index, condition in enumerate(conditions):
            sd = {"sd_evaluability": "not_evaluable_on_sd" if index in lost else "evaluable"}
            if drop_field_for == number:
                sd = {}
            epochs.append({"sequence_index": index, "condition_hz": condition, "sd": sd})
        # D-96: B: features record which SD epochs their SD Run spectrum left out (the D-96 list).
        if number in (spectrum_block_by_run or {}):
            block = spectrum_block_by_run[number]
            if block is not None:
                manifest["sd_run_spectrum_exclusion"] = block
        elif lost:
            manifest["sd_run_spectrum_exclusion"] = sd_run_spectrum_exclusion(epochs)
        placement = (placement_by_run or {}).get(number, d98_manifest_fields())
        extraction = {"root": extraction_root, "manifest": {"sd_row_repairs": {"repairs": (repairs_by_run or {}).get(number, [])}, **placement}}
        feature = {
            "run_feature_id": f"{run_id}_f", "path": Path("d96") / run_id, "manifest": manifest,
            "source_epochs": epochs, "feature_manifest_ref": f"runs/{run_id}/m.json",
        }
        feature["source_extraction"] = extraction if drop_manifest_for != number else {"root": extraction_root}
        features.append(feature)
        verified[run_id] = {"root": Path("d96") / run_id, "manifest": manifest, "arrays": arrays}
    monkeypatch.setattr("eeg.analysis.scientific_inputs.verify_ordinary_run_features",
                        lambda _r, *, expected_run_id, **_k: verified[expected_run_id])
    monkeypatch.setattr("eeg.analysis.scientific_inputs._json", lambda _p: registry)
    monkeypatch.setattr(
        "eeg.analysis.scientific_inputs._time_by_epoch",
        lambda _root, epochs: (
            {f"{_root.name}:epoch:{int(r['sequence_index']):02d}": float(r["sequence_index"]) for r in epochs},
            {"included_epoch_identities": [f"{_root.name}:epoch:{int(r['sequence_index']):02d}" for r in epochs]},
        ),
    )
    return features


def test_a_23_epoch_sd_cell_drops_the_epoch_from_the_cell_and_the_observations(monkeypatch, tmp_path):
    # Run 1 loses epoch 5 (condition 80 Hz, the 2nd condition): its SD cell rests on 23 epochs.
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}})
    result = prepare_scientific_inputs(features)
    component = next(iter(result["run_component_cells_db"]))
    cell = result["run_component_cells_db"][component]
    condition_epochs = [i for i in range(96) if CONDITIONS[i % 4] == 80]
    kept = [i for i in condition_epochs if i != 5]
    assert cell[0, 0, 1] == pytest.approx(10.0 * np.log10(np.mean([i + 1 for i in kept])))
    assert cell[1, 0, 1] == pytest.approx(10.0 * np.log10(np.mean([i + 1 for i in condition_epochs])))
    # Wireless (stream index 1) keeps all 24 epochs in the lost-epoch Run.
    assert cell[0, 1, 1] == pytest.approx(0.0)
    sd_epochs_run1 = [o for o in result["observations"][component] if o["run_id"] == "run_001" and o["stream"] == "sd"]
    wireless_run1 = [o for o in result["observations"][component] if o["run_id"] == "run_001" and o["stream"] == "wireless"]
    assert len(sd_epochs_run1) == 95 and len(wireless_run1) == 96
    assert "run_001:epoch:05" not in {o["run_epoch_id"] for o in sd_epochs_run1}
    evidence = result["acquisition_qc_evidence"][0]
    assert evidence["sd_not_evaluable_sequence_indices"] == [5]
    assert evidence["sd_epoch_floor"]["per_condition"]["80"]["sd_epochs_used"] == 23


def test_two_lost_in_one_condition_aborts_with_the_floor_error(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, lost_by_run={3: {1, 5}})  # both 80 Hz
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_epoch_floor_not_met"
    assert "run_003" in str(raised.value)


def test_a_run_without_the_extraction_listing_fails_closed(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, drop_manifest_for=2)
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_d96_evidence_missing"


def test_an_epoch_without_sd_evaluability_fails_closed(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, drop_field_for=4)
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_d96_evidence_missing"


def test_repairs_and_floor_reach_the_report_summary_and_appendix(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}}, repairs_by_run={1: [REPAIR]})
    inputs = prepare_scientific_inputs(features)
    dataset = {"accepted_inputs": [{"run_id": f"run_{n:03d}"} for n in range(1, 25)], "dataset_id": "d96"}
    summary = build_acquisition_qc_summary(dataset, inputs)
    first, second = summary["runs"][0], summary["runs"][1]
    assert first["sd_corrupt_row_repairs"] == [REPAIR]
    assert first["sd_not_evaluable_sequence_indices"] == [5]
    assert first["retained_epoch_completeness"] == "complete_96_of_96_sd_95_of_96_evaluable"
    assert first["sd_epoch_floor_per_condition"]["80"]["sd_epochs_used"] == 23
    assert second["retained_epoch_completeness"] == "complete_96_of_96"
    assert summary["aggregate"]["complete_retained_epoch_run_count"] == 23
    assert first["slice_placement"]["pause_rule_status"] == "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)"


def test_appendix_lists_every_repair_and_the_per_condition_floor():
    from eeg.reports.appendix import build_appendix_model
    from tests.test_appendix_figure_numbering import _minimal_main_model

    runs = [
        {"run_id": "run_001", "sd_corrupt_row_repairs": [REPAIR], "sd_not_evaluable_sequence_indices": [5],
         "sd_epoch_floor_per_condition": {"72": {"planned": 24, "sd_epochs_used": 24, "sd_epochs_lost": 0, "within_floor": True},
                                          "80": {"planned": 24, "sd_epochs_used": 23, "sd_epochs_lost": 1, "within_floor": True}}},
        {"run_id": "run_002", "sd_corrupt_row_repairs": [], "sd_not_evaluable_sequence_indices": []},
    ]
    model = build_appendix_model(_minimal_main_model(), {"acquisition_qc_reporting_support": {"runs": runs, "aggregate": {}}}, [])
    tables = {t["table_id"]: t for section in model["sections"] for t in section.get("tables") or []}
    repairs = tables["appendix-sd-row-repairs"]
    assert len(repairs["rows"]) == 2
    assert repairs["rows"][0][:3] == ["run_001", "cyton", "A"] and repairs["rows"][0][7] == "yes"
    assert repairs["rows"][1][1] == "none"
    floor = tables["appendix-sd-epoch-floor"]
    assert [row[1:5] for row in floor["rows"]] == [["72 Hz", "24", "24", "0"], ["80 Hz", "24", "23", "1"]]


def test_appendix_carries_the_slice_placement_table_and_the_d98_text(monkeypatch, tmp_path):
    from eeg.reports.appendix import build_appendix_model
    from tests.test_appendix_figure_numbering import _minimal_main_model

    inputs = prepare_scientific_inputs(_build(monkeypatch, tmp_path, placement_by_run={n: d98_manifest_fields(25.0) for n in range(1, 25)}))
    dataset = {"accepted_inputs": [{"run_id": f"run_{n:03d}"} for n in range(1, 25)], "dataset_id": "d98"}
    support = build_acquisition_qc_summary(dataset, inputs)
    model = build_appendix_model(_minimal_main_model(), {"acquisition_qc_reporting_support": support}, [])
    tables = {t["table_id"]: t for section in model["sections"] for t in section.get("tables") or []}
    table = tables["appendix-slice-placement"]
    assert table["title"] == "Epoch placement on the computer's clock (D-98)"  # pm574 A5: one term
    first = table["rows"][0]
    assert first[0] == "run_001" and "25.0 ms" in first[1] and "decided: D-115" in first[1]
    assert "decided: D-115" in first[2] and first[3] == "250.43 Hz; 194 anchor attempts"
    assert first[4].startswith("none (a C3a failure refuses the Run)") and first[5] == "3" and first[6] == "7, 8; no reading: 95" and first[7] == "7, 9; no reading: 95"
    # PM pm446 item 1: the appendix has no decision table any more (the index stays in the bundle).
    assert "appendix-decisions" not in tables


def test_features_built_from_a_different_extraction_fail_closed(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, stale_digest_for=6)
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_feature_extraction_digest_mismatch"
    assert "re-run features" in str(raised.value) and "run_006" in str(raised.value)


def test_features_without_a_recorded_extraction_digest_fail_closed(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path)
    for feature in features:
        del feature["manifest"]["source_run_extraction"]["manifest_sha256"]
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_feature_extraction_digest_mismatch"


def test_the_digest_is_the_hash_of_the_manifest_file_bytes(tmp_path):
    import hashlib

    (tmp_path / "extraction_manifest.json").write_bytes(b'{"a": 1}\n')
    assert extraction_manifest_digest(tmp_path) == hashlib.sha256(b'{"a": 1}\n').hexdigest()
    (tmp_path / "extraction_manifest.json").write_bytes(b'{"a": 2}\n')
    assert extraction_manifest_digest(tmp_path) != hashlib.sha256(b'{"a": 1}\n').hexdigest()


# --- D-98: the slices must have been placed from the marker send times -------------------------------------------


def test_a_valid_placement_passes_and_reaches_the_qc_evidence_and_report_summary(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, placement_by_run={n: d98_manifest_fields(25.0) for n in range(1, 25)})
    inputs = prepare_scientific_inputs(features)
    placement = inputs["acquisition_qc_evidence"][0]["d98_placement"]
    assert placement["latency_allowance_ms"] == 25.0 and "decided: D-115" in placement["latency_allowance_status"]
    assert placement["board_rate_hz_vs_host"] == 250.43 and placement["anchor_attempts_used"] == 194
    assert placement["c3a_attempts_disagree"] == [3] and placement["c3b_epochs_with_pause_in_bracket"] == [7, 8]
    assert placement["pause_rule_status"] == "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)" and placement["pause_handling"].startswith("unchanged")
    assert placement["live_rows_lost_or_pause_in_bracket"] == [7, 9] and placement["live_c3_tolerance_ms"] == 12.0
    summary = build_acquisition_qc_summary({"accepted_inputs": [{"run_id": f"run_{n:03d}"} for n in range(1, 25)]}, inputs)
    assert summary["runs"][0]["slice_placement"]["c3b_epochs_with_pause_in_bracket"] == [7, 8]


def test_a_missing_placement_block_fails_closed(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, placement_by_run={2: {}})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_d98_placement_missing"
    assert "re-extract" in str(raised.value) and "(D-98)" in str(raised.value) and "run_002" in str(raised.value)


def test_a_placement_record_without_c3_readings_fails_closed(monkeypatch, tmp_path):
    no_c3 = d98_manifest_fields()
    del no_c3["host_placement"]["c3"]
    features = _build(monkeypatch, tmp_path, placement_by_run={6: no_c3})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_d98_placement_missing" and "C3" in str(raised.value)


def test_a_pre_d98_extraction_rebuilt_gives_a_new_digest_and_the_old_features_are_refused(monkeypatch, tmp_path):
    """A pre-D-98 manifest has sd_row_repairs but no host_placement; once re-extracted its digest differs, so features
    built on the old one are refused (the digest binding), and the old manifest alone fails the D-98 gate."""
    root = tmp_path / "re"
    root.mkdir()
    (root / "extraction_manifest.json").write_text('{"sd_row_repairs": {"repairs": []}}', encoding="utf-8")
    old_digest = extraction_manifest_digest(root)
    (root / "extraction_manifest.json").write_text(json.dumps({"sd_row_repairs": {"repairs": []}, **d98_manifest_fields()}), encoding="utf-8")
    assert extraction_manifest_digest(root) != old_digest
    features = _build(monkeypatch, tmp_path, stale_digest_for=3)  # features recorded against the earlier digest
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_feature_extraction_digest_mismatch"
    pre = _build(monkeypatch, tmp_path, placement_by_run={4: {}})
    with pytest.raises(AnalysisError) as gate:
        prepare_scientific_inputs(pre)
    assert gate.value.code == "scientific_d98_placement_missing"


def test_the_legacy_live_clock_basis_is_rejected_by_name(monkeypatch, tmp_path):
    legacy = d98_manifest_fields(basis="live_clock_legacy")
    features = _build(monkeypatch, tmp_path, placement_by_run={5: legacy})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_d98_placement_missing" and "live_clock_legacy" in str(raised.value)


def test_an_allowance_that_differs_from_the_source_identity_or_is_not_finite_fails_closed(monkeypatch, tmp_path):
    differs = d98_manifest_fields(0.0)
    differs["source_identity"]["slice_placement"]["latency_allowance_ms"] = 25.0
    for bad in (differs, d98_manifest_fields(float("nan"))):
        features = _build(monkeypatch, tmp_path, placement_by_run={7: bad})
        with pytest.raises(AnalysisError) as raised:
            prepare_scientific_inputs(features)
        assert raised.value.code == "scientific_d98_placement_missing"


def test_runs_extracted_with_different_allowances_fail_with_their_own_error(monkeypatch, tmp_path):
    features = _build(monkeypatch, tmp_path, placement_by_run={9: d98_manifest_fields(54.0)})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_d98_latency_allowance_inconsistent"


def test_the_d98_placement_table_says_flagged_live_slices_are_used_as_placed():
    from pathlib import Path
    source = Path(__file__).resolve().parent.parent.joinpath("eeg", "reports", "appendix.py").read_text(encoding="utf-8")
    assert "are used as placed. Their start is not corrected" in source


def test_the_appendix_says_no_reading_for_the_last_epoch_and_not_recorded_for_missing_keys(monkeypatch, tmp_path):
    from eeg.reports.appendix import build_appendix_model
    from tests.test_appendix_figure_numbering import _minimal_main_model

    old = d98_manifest_fields()
    for key in ("attempts_disagree", "no_bracket"):
        old["host_placement"]["c3_live"].pop(key)
    del old["host_placement"]["guard_consequence"]
    inputs = prepare_scientific_inputs(_build(monkeypatch, tmp_path, placement_by_run={2: old}))
    support = build_acquisition_qc_summary({"accepted_inputs": [{"run_id": f"run_{n:03d}"} for n in range(1, 25)]}, inputs)
    model = build_appendix_model(_minimal_main_model(), {"acquisition_qc_reporting_support": support}, [])
    rows = {t["table_id"]: t for s in model["sections"] for t in s.get("tables") or []}["appendix-slice-placement"]["rows"]
    complete, older = rows[0], rows[1]
    assert complete[6] == "7, 8; no reading: 95" and complete[7] == "7, 9; no reading: 95"
    assert complete[9] == "4" and complete[10] == "none" and complete[11] == "SD: 7; live: 7, 9"
    assert older[9] == "not recorded" and older[10] == "not recorded" and older[11] == "SD: not recorded; live: not recorded"
    assert "no reading" not in older[7]


# --- D-96: B: the SD Run spectrum leaves out the same SD epochs as the SD cell --------------------------------------


def test_features_whose_sd_spectrum_kept_the_not_evaluable_epoch_are_refused(monkeypatch, tmp_path):
    # Run 1 loses SD epoch 5, but its features carry no exclusion record (a pre-D-96: B build
    # that averaged all 24): the spectrum and the cell would disagree, so the analysis refuses.
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}}, spectrum_block_by_run={1: None})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_run_spectrum_exclusion_mismatch"
    assert "run_001" in str(raised.value) and "D-96: B" in str(raised.value)


def test_features_that_left_out_a_different_sd_epoch_are_refused(monkeypatch, tmp_path):
    other = [{"sequence_index": i, "condition_hz": CONDITIONS[i % 4],
              "sd": {"sd_evaluability": "not_evaluable_on_sd" if i == 9 else "evaluable"}} for i in range(96)]
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}},
                      spectrum_block_by_run={1: sd_run_spectrum_exclusion(other)})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_run_spectrum_exclusion_mismatch"


def test_the_right_epoch_under_the_wrong_condition_is_refused(monkeypatch, tmp_path):
    # The combined set matches (epoch 5), but the record files it under 72 Hz, not 80 Hz.
    block = sd_run_spectrum_exclusion(
        [{"sequence_index": i, "condition_hz": CONDITIONS[i % 4],
          "sd": {"sd_evaluability": "not_evaluable_on_sd" if i == 5 else "evaluable"}} for i in range(96)]
    )
    moved = block["per_condition"]
    moved[0].update(excluded_sequence_indices=[5], used_epoch_count=23)
    moved[1].update(excluded_sequence_indices=[], used_epoch_count=24)
    features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}}, spectrum_block_by_run={1: block})
    with pytest.raises(AnalysisError) as raised:
        prepare_scientific_inputs(features)
    assert raised.value.code == "scientific_sd_run_spectrum_exclusion_mismatch"


def test_used_epoch_counts_and_the_record_flag_reach_the_inputs(monkeypatch, tmp_path):
    result = prepare_scientific_inputs(_build(monkeypatch, tmp_path, lost_by_run={1: {5}}))
    counts = result["run_psd_used_epoch_count"]
    assert counts.shape == (24, 2, 4)
    assert counts[0, 0].tolist() == [24, 23, 24, 24]  # SD (scientific order SD, Wireless)
    assert counts[0, 1].tolist() == [24, 24, 24, 24] and int(counts[1:].min()) == 24
    evidence = result["acquisition_qc_evidence"]
    assert evidence[0]["sd_run_spectrum_exclusion_record"] == "recorded"
    # A Run with no loss whose features carry no record (pre-D-96: B) is flagged, not silent.
    assert evidence[1]["sd_run_spectrum_exclusion_record"] == "absent_pre_d96b_features_nothing_was_lost"
