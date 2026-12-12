"""D-96: B -- the SD Run spectrum leaves out the SD epoch D-96 calls "not evaluable".

Decision (human researcher, relayed by the PM at issue #588 comment 6854296348): "D-96: B".
The not-evaluable SD epoch is left out of the SD Run spectrum (and what uses it) too, as it is
already left out of the SD cell and the component/effect maps. The live stream keeps its 24.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from eeg.analysis.confirmatory_families import _card_power_db_at
from eeg.analysis.contracts import AnalysisError
from eeg.analysis.d100_sensitivity import SD_REPAIRED_ROWS_DROP
from eeg.analysis.processing import PIPELINES
from eeg.analysis.run_features import (
    DEFAULT_FEATURE_CONFIG_ID,
    FREQUENCIES_HZ,
    SD_RUN_SPECTRUM_EXCLUSION_SCHEMA,
    aggregate_run_spectra,
    expected_run_spectrum_epoch_counts,
    sd_run_spectrum_excluded_indices,
    sd_run_spectrum_exclusion,
)
from eeg.analysis.scientific_inputs import prepare_scientific_inputs
from tests.test_d96_scientific_inputs import _build

ROOT = Path(__file__).resolve().parent.parent
CONDITIONS = (72, 80, 90, 120)
WIRELESS, SD = 0, 1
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


def _epoch_psd() -> tuple[np.ndarray, np.ndarray]:
    """Epoch k carries density k+1 on every channel and bin, on both streams (wireless above 62.5 Hz unavailable)."""

    psd = np.empty((96, 2, len(PIPELINES), 16, 501), dtype="<f8")
    psd[:] = (np.arange(96, dtype="<f8") + 1.0)[:, None, None, None, None]
    available = np.ones((96, 2, len(PIPELINES), 501), dtype="u1")
    available[:, WIRELESS, :, 251:] = 0
    psd[:, WIRELESS, :, :, 251:] = np.nan
    return psd, available


def _members(condition: int) -> list[int]:
    return [index for index in range(96) if CONDITIONS[index % 4] == condition]


def test_a_23_epoch_sd_spectrum_is_the_mean_of_the_23_not_the_24():
    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({5}), psd, available)
    members = _members(80)
    kept = [index + 1.0 for index in members if index != 5]
    every = [index + 1.0 for index in members]
    sd_spectrum = spectra["run_psd_linear_uv2_per_hz"][SD, 0, COND_80]
    assert np.allclose(sd_spectrum, np.mean(kept))
    assert not np.isclose(np.mean(kept), np.mean(every))
    assert np.all(spectra["run_psd_epoch_count"][SD, :, COND_80] == 23)
    assert np.all(spectra["run_psd_availability_mask"][SD, :, COND_80] == 1)
    assert np.allclose(spectra["run_psd_db"][SD, 0, COND_80], 10.0 * np.log10(np.mean(kept)))
    block = spectra["sd_run_spectrum_exclusion"]
    assert block["schema_version"] == SD_RUN_SPECTRUM_EXCLUSION_SCHEMA
    assert block["decision"] == "D-96: B" and block["live_stream_affected"] is False
    assert block["sd_not_evaluable_sequence_indices"] == [5]
    assert block["per_condition"][COND_80] == {
        "condition_hz": 80, "planned_epoch_count": 24, "excluded_sequence_indices": [5],
        "used_epoch_count": 23, "within_floor": True,
    }


def test_the_live_spectrum_and_the_other_sd_conditions_keep_all_24():
    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({5}), psd, available)
    every_80 = np.mean([index + 1.0 for index in _members(80)])
    live = spectra["run_psd_linear_uv2_per_hz"][WIRELESS, 0, COND_80]
    assert np.allclose(live[:, :251], every_80) and np.all(np.isnan(live[:, 251:]))
    assert np.all(spectra["run_psd_epoch_count"][WIRELESS, :, COND_80, :251] == 24)
    for condition_index, condition in enumerate(CONDITIONS):
        if condition == 80:
            continue
        expected = np.mean([index + 1.0 for index in _members(condition)])
        assert np.allclose(spectra["run_psd_linear_uv2_per_hz"][SD, 0, condition_index], expected)
        assert np.all(spectra["run_psd_epoch_count"][SD, :, condition_index] == 24)


def test_without_a_lost_epoch_the_spectrum_is_unchanged():
    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs(), psd, available)
    for condition_index, condition in enumerate(CONDITIONS):
        expected = np.mean([index + 1.0 for index in _members(condition)])
        assert np.allclose(spectra["run_psd_linear_uv2_per_hz"][SD, 0, condition_index], expected)
    assert np.all(spectra["run_psd_epoch_count"][SD] == 24)
    assert spectra["sd_run_spectrum_exclusion"]["sd_not_evaluable_sequence_indices"] == []


def test_a_condition_that_loses_more_than_one_sd_epoch_gets_no_sd_spectrum():
    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({1, 5}), psd, available)  # both 80 Hz: over the D-96 floor
    assert np.all(spectra["run_psd_availability_mask"][SD, :, COND_80] == 0)
    assert np.all(np.isnan(spectra["run_psd_linear_uv2_per_hz"][SD, :, COND_80]))
    assert spectra["sd_run_spectrum_exclusion"]["per_condition"][COND_80]["within_floor"] is False
    # Other conditions and the live stream are still complete.
    assert np.all(spectra["run_psd_availability_mask"][SD, :, 0] == 1)
    assert np.all(spectra["run_psd_availability_mask"][WIRELESS, :, COND_80, :251] == 1)


def test_a_23rd_epoch_unavailable_for_another_reason_is_not_accepted():
    # Without a D-96 loss, an SD condition with only 23 available epochs stays incomplete.
    psd, available = _epoch_psd()
    available[9, SD, :, :] = 0
    psd[9, SD] = np.nan
    spectra = aggregate_run_spectra(_epochs(), psd, available)
    assert np.all(spectra["run_psd_availability_mask"][SD, :, COND_80] == 0)
    assert np.all(spectra["run_psd_epoch_count"][SD, :, COND_80] == 23)


def test_an_epoch_without_sd_evaluability_fails_closed():
    epochs = _epochs()
    epochs[3]["sd"] = {}
    psd, available = _epoch_psd()
    with pytest.raises(AnalysisError) as raised:
        aggregate_run_spectra(epochs, psd, available)
    assert raised.value.code == "scientific_sd_d96_evidence_missing"


def test_verification_accepts_23_only_with_the_exclusion_record():
    counts, allowed = expected_run_spectrum_epoch_counts(None)
    assert np.all(counts == 24) and np.all(allowed)
    block = sd_run_spectrum_exclusion(_epochs({5}))
    counts, allowed = expected_run_spectrum_epoch_counts(block)
    assert counts[SD, COND_80] == 23 and counts[WIRELESS, COND_80] == 24
    assert np.all(allowed)
    over = sd_run_spectrum_exclusion(_epochs({1, 5}))
    _counts, allowed = expected_run_spectrum_epoch_counts(over)
    assert not allowed[SD, COND_80] and allowed[WIRELESS, COND_80]
    assert sd_run_spectrum_excluded_indices({"sd_run_spectrum_exclusion": block}) == {5}
    assert sd_run_spectrum_excluded_indices({}) == set()


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda b: b["per_condition"][1].update(used_epoch_count=24),
        lambda b: b["per_condition"][1].update(within_floor=False),
        lambda b: b.update(schema_version="other"),
        lambda b: b["per_condition"].pop(),
    ],
)
def test_a_malformed_exclusion_record_is_refused(corrupt):
    block = sd_run_spectrum_exclusion(_epochs({5}))
    corrupt(block)
    with pytest.raises(AnalysisError) as raised:
        expected_run_spectrum_epoch_counts(block)
    assert raised.value.code == "existing_analysis_corrupt"


def test_the_feature_config_id_changed_and_every_default_names_it():
    assert DEFAULT_FEATURE_CONFIG_ID == "experiment1_continuous_full_10s_features_v3"
    for relative in ("eeg/api_models.py", "eeg/pipeline_stages.py", "eeg/analysis/__main__.py"):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "experiment1_continuous_full_10s_features_v2" not in source, relative
        assert DEFAULT_FEATURE_CONFIG_ID in source, relative


def test_the_supporting_difference_of_differences_card_input_uses_the_23_epoch_spectrum():
    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({5}), psd, available)
    # (Run, condition, channel, frequency): the card's Run-mean spectrum, as scientific_inputs passes it on.
    card = np.repeat(spectra["run_psd_linear_uv2_per_hz"][SD, 0][None], 24, axis=0)
    power_db = _card_power_db_at(card, FREQUENCIES_HZ, 30.0)
    kept = np.mean([index + 1.0 for index in _members(80) if index != 5])
    every = np.mean([index + 1.0 for index in _members(80)])
    # A flat density over the +/-0.5 Hz window integrates to density x 1 Hz.
    assert power_db[0, COND_80] == pytest.approx(10.0 * np.log10(kept))
    assert power_db[0, COND_80] != pytest.approx(10.0 * np.log10(every))


def test_the_analysis_accepts_a_23_epoch_run_whose_features_record_the_exclusion(monkeypatch, tmp_path):
    for mode in ({}, {"sd_repaired_rows": SD_REPAIRED_ROWS_DROP}):
        # No repaired rows, so D-100 drop mode drops only what D-96 already drops.
        features = _build(monkeypatch, tmp_path, lost_by_run={1: {5}})
        result = prepare_scientific_inputs(features, **mode)
        assert result["acquisition_qc_evidence"][0]["sd_not_evaluable_sequence_indices"] == [5]
        assert np.isfinite(result["run_psd_linear_uv2_per_hz"][0]).any()


# --- a 23-epoch SD feature set saved to disk and read back through verification (F5) -------------------------------


def _publish(root: Path, spectra: dict, block: dict | None) -> Path:
    """Write a minimal Run-feature publication holding ``spectra`` and verify-relevant arrays."""

    import json

    from eeg.analysis.components import build_component_registry
    from eeg.analysis.run_features import (
        ANALYSIS_READY_PIPELINES,
        ORDINARY_RUN_FEATURE_FILENAME,
        ORDINARY_RUN_FEATURE_SCHEMA,
        SD_RUN_SPECTRUM_EXCLUSION_KEY,
    )
    from eeg.analysis.storage import write_array

    registry = build_component_registry()
    components = len(registry["components"])
    psd, available = _epoch_psd()
    ready = len(ANALYSIS_READY_PIPELINES)
    arrays = {
        "frequency_hz": FREQUENCIES_HZ,
        "epoch_psd_uv2_per_hz": psd,
        "epoch_psd_availability_mask": available,
        "component_target_power_uv2": np.ones((96, 2, len(PIPELINES), components, 16)),
        "component_whole_head_power_db": np.zeros((96, 2, len(PIPELINES), components)),
        "component_availability_mask": np.ones((96, 2, len(PIPELINES), components), dtype="u1"),
        "run_psd_linear_uv2_per_hz": spectra["run_psd_linear_uv2_per_hz"],
        "run_psd_db": spectra["run_psd_db"],
        "run_psd_availability_mask": spectra["run_psd_availability_mask"],
        "run_psd_epoch_count": spectra["run_psd_epoch_count"],
        "channel_target_power_uv2": np.ones((96, 2, ready, 2, 16)),
        "whole_head_power_db": np.zeros((96, 2, ready, 2)),
        "primary_availability_mask": np.ones((96, 2, ready, 2), dtype="u1"),
    }
    metadata = {}
    for name, array in arrays.items():
        item = write_array(root / "arrays" / f"{name}.npy", np.asarray(array))
        item["path"] = Path(item["path"]).relative_to(root).as_posix()
        metadata[name] = item
    manifest = {
        "schema_version": ORDINARY_RUN_FEATURE_SCHEMA,
        "run_id": "run_001",
        "attempt_id": "attempt_01",
        "feature_configuration": {"id": DEFAULT_FEATURE_CONFIG_ID, "version": "1"},
        "array_metadata": metadata,
        "component_registry_digest": registry["registry_digest"],
        "processing_evidence": {"record_count": 0},
    }
    if block is not None:
        manifest[SD_RUN_SPECTRUM_EXCLUSION_KEY] = block
    (root / ORDINARY_RUN_FEATURE_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    (root / "component_control_registry.v1.json").write_text(json.dumps(registry), encoding="utf-8")
    (root / "processing_evidence.v1.jsonl").write_text("", encoding="utf-8")
    return root


def test_a_saved_23_epoch_sd_feature_set_verifies_and_reads_back(tmp_path):
    from eeg.analysis.run_features import verify_ordinary_run_features

    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({5}), psd, available)
    root = _publish(tmp_path / "features", spectra, spectra["sd_run_spectrum_exclusion"])
    verified = verify_ordinary_run_features(
        root, expected_run_id="run_001", expected_config_id=DEFAULT_FEATURE_CONFIG_ID
    )
    arrays = verified["arrays"]
    assert np.all(arrays["run_psd_epoch_count"][SD, :, COND_80] == 23)
    assert np.all(arrays["run_psd_availability_mask"][SD, :, COND_80] == 1)
    kept = np.mean([index + 1.0 for index in _members(80) if index != 5])
    assert np.allclose(arrays["run_psd_linear_uv2_per_hz"][SD, 0, COND_80], kept)
    assert sd_run_spectrum_excluded_indices(verified["manifest"]) == {5}


def test_a_saved_23_epoch_sd_cell_marked_available_without_the_record_is_refused(tmp_path):
    from eeg.analysis.run_features import verify_ordinary_run_features

    psd, available = _epoch_psd()
    spectra = aggregate_run_spectra(_epochs({5}), psd, available)
    root = _publish(tmp_path / "features", spectra, None)
    with pytest.raises(AnalysisError) as raised:
        verify_ordinary_run_features(root, expected_config_id=DEFAULT_FEATURE_CONFIG_ID)
    assert raised.value.code == "existing_analysis_corrupt"
    assert "inconsistent with its epoch counts" in str(raised.value)
