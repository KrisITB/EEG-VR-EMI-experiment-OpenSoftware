import json
import math

import numpy as np
import pytest
from brainflow.board_shim import BoardShim
from brainflow.data_filter import FilterTypes, NoiseTypes

from eeg import cyton_impedance_estimator as estimator
from eeg.cyton_impedance_transaction import CytonImpedanceAcquisition


pytestmark = pytest.mark.tier1


def acquisition(channel=1, data=None):
    return CytonImpedanceAcquisition(
        transaction_id="11111111-1111-1111-1111-111111111111",
        channel=channel,
        selector="12345678QWERTYUI"[channel - 1],
        connection_generation=1,
        status="acquired",
        blocking_reasons=[],
        warnings=[],
        events=[],
        configuration_snapshot={},
        active_command=f"x{'12345678QWERTYUI'[channel - 1]}000100Xz{'12345678QWERTYUI'[channel - 1]}01Z",
        active_response={"classification": "acknowledged"},
        disable_restore_command="restore",
        disable_restore_response={"classification": "acknowledged"},
        prior_stream_intent=True,
        prior_stream_restored=True,
        restoration_status="acknowledged",
        active_sample_count=625,
        board_data=data,
    )


def board_data(channel=1, signal=None):
    values = np.zeros((32, 625), dtype=np.float64)
    eeg_rows = BoardShim.get_eeg_channels(2)
    timestamp_row = BoardShim.get_timestamp_channel(2)
    values[timestamp_row] = np.arange(625, dtype=np.float64) / 125.0
    values[eeg_rows[channel - 1]] = (
        np.asarray(signal, dtype=np.float64)
        if signal is not None
        else np.sin(2 * np.pi * 31.25 * np.arange(625) / 125.0) * 1000.0
    )
    return values


def test_filter_calls_exact_pinned_source_default_order(monkeypatch):
    calls = []

    def bandpass(data, fs, low, high, order, family, ripple):
        calls.append(("bandpass", fs, low, high, order, family, ripple))

    def noise(data, fs, kind):
        calls.append(("noise", fs, kind))

    monkeypatch.setattr(estimator.DataFilter, "perform_bandpass", bandpass)
    monkeypatch.setattr(estimator.DataFilter, "remove_environmental_noise", noise)
    source = np.arange(625, dtype=np.float64)
    result = estimator.apply_compatibility_filter(source, 125)

    assert np.array_equal(result, source)
    assert calls == [
        ("bandpass", 125, 5.0, 50.0, 4, FilterTypes.BUTTERWORTH.value, 1.0),
        ("noise", 125, NoiseTypes.FIFTY.value),
        ("noise", 125, NoiseTypes.SIXTY.value),
    ]


def test_filter_rejects_wrong_rate_and_short_inventory():
    with pytest.raises(ValueError, match="125 SPS"):
        estimator.apply_compatibility_filter(np.zeros(625), 250)
    with pytest.raises(ValueError, match="625"):
        estimator.apply_compatibility_filter(np.zeros(624), 125)


def test_formula_vectors_cover_clamp_boundary_and_high_values():
    threshold = 2200.0 * 6e-9 / math.sqrt(2.0) * 1e6
    negative, clamped = estimator.calculate_compatibility_estimate(threshold - 0.1)
    assert negative < 0
    assert clamped == 0
    boundary, boundary_clamped = estimator.calculate_compatibility_estimate(threshold)
    assert boundary == pytest.approx(0.0, abs=1e-9)
    assert boundary_clamped == pytest.approx(0.0, abs=1e-9)
    positive, estimate = estimator.calculate_compatibility_estimate(threshold + 0.1)
    assert positive > 0
    assert estimate == positive
    high, high_clamped = estimator.calculate_compatibility_estimate(18553.0)
    assert high > 4_000_000
    assert high_clamped == high
    with pytest.raises(ValueError, match="finite"):
        estimator.calculate_compatibility_estimate(float("nan"))
    with pytest.raises(ValueError, match="finite"):
        estimator.calculate_compatibility_estimate(float("inf"))


def test_legacy_estimator_uses_exact_final_125_rows_population_std(monkeypatch):
    # T-246: this is the legacy method's estimator (selected by the legacy id).
    signal = np.concatenate((np.full(500, 9999.0), np.arange(125, dtype=np.float64)))
    monkeypatch.setattr(estimator, "apply_compatibility_filter", lambda data, _fs: data.copy())
    result = estimator.estimate_acquisition(
        acquisition(data=board_data(signal=signal)), method_id=estimator.LEGACY_METHOD_ID
    )
    assert result["method_id"] == estimator.LEGACY_METHOD_ID

    assert result["active_sample_count"] == 625
    assert result["retained_sample_count"] == 125
    assert result["population_std_uV"] == pytest.approx(float(np.std(np.arange(125), ddof=0)))
    assert result["raw_mean_uV"] == pytest.approx(float(np.mean(signal)))
    assert result["manual_gain_correction"] is None
    assert result["brainflow_output_units"] == "gain-aware microvolts"


def test_estimator_rejects_nonfinite_timestamp_and_target_sample():
    timestamps_bad = board_data()
    timestamps_bad[BoardShim.get_timestamp_channel(2), 10] = np.nan
    with pytest.raises(ValueError, match="timestamps"):
        estimator.estimate_acquisition(acquisition(data=timestamps_bad))
    signal_bad = board_data()
    signal_bad[BoardShim.get_eeg_channels(2)[0], 10] = np.inf
    with pytest.raises(ValueError, match="Target-channel"):
        estimator.estimate_acquisition(acquisition(data=signal_bad))


def test_compact_raw_evidence_is_bounded_reproducible_and_qc_only(tmp_path):
    # T-246: the final-1-s estimator slice is the legacy method's evidence
    # shape; the current method's shape is tested in
    # tests/test_impedance_legacy_diagnostic_only_t246.py.
    item = acquisition(data=board_data())
    item.method_id = estimator.LEGACY_METHOD_ID
    record = estimator.publish_bounded_raw_evidence(item, tmp_path)
    path = tmp_path / item.transaction_id / "impedance_window.v1.npz"

    assert path.is_file()
    assert record["shape"] == [16, 625]
    assert record["estimator_shape"] == [16, 125]
    assert record["scientific_analysis_eligible"] is False
    assert record["reference"] == f"{item.transaction_id}/impedance_window.v1.npz"
    assert str(tmp_path) not in record["reference"]
    assert record["byte_size"] == path.stat().st_size
    assert record["byte_size"] < estimator.MAX_RAW_EVIDENCE_BYTES
    with np.load(path, allow_pickle=False) as content:
        assert content["eeg_uv"].shape == (16, 625)
        assert content["estimator_eeg_uv"].shape == (16, 125)
        assert content["timestamps"].shape == (625,)
        metadata = json.loads(str(content["metadata_json"]))
    assert metadata["evidence_class"] == "operational_qc_only"
    assert metadata["scientific_analysis_eligible"] is False


def test_failed_raw_evidence_publication_removes_incomplete_staging(monkeypatch, tmp_path):
    item = acquisition(data=board_data())

    def fail(*_args, **_kwargs):
        raise OSError("injected publication failure")

    monkeypatch.setattr(estimator.np, "savez_compressed", fail)
    with pytest.raises(OSError, match="injected"):
        estimator.publish_bounded_raw_evidence(item, tmp_path)

    assert not (tmp_path / item.transaction_id).exists()


def test_legacy_method_record_is_fixed_and_dashboard_independent():
    # T-246: the GUI v6.0.0-beta.1 filter pipeline is the legacy method's.
    record = estimator.method_record(estimator.LEGACY_METHOD_ID)
    assert record == estimator.legacy_method_record()
    assert record["method_id"] == estimator.LEGACY_METHOD_ID
    assert record["openbci_gui"]["commit"] == estimator.OPENBCI_GUI_COMMIT
    assert record["brainflow"]["commit"] == estimator.BRAINFLOW_COMMIT
    assert record["filter_pipeline"]["operation_order"] == "bandpass_then_50_then_60"
    assert record["retained_estimator_tail_rows"] == 125
    assert record["standard_deviation"] == "population ddof=0"
    assert record["exact_gui_value_claimed"] is False
    assert "dashboard" in record["filter_pipeline"]["padding_transient_behavior"]


def test_new_method_record_is_fixed_and_dashboard_independent():
    record = estimator.method_record()
    assert record["method_id"] == estimator.METHOD_ID
    assert record["openbci_gui"]["commit"] == estimator.OPENBCI_GUI_COMMIT
    assert record["brainflow"]["commit"] == estimator.BRAINFLOW_COMMIT
    assert record["filter_pipeline"]["filter_id"] == estimator.TONE_FILTER_ID
    assert record["estimator_window"]["window_count"] == 5
    assert record["exact_gui_value_claimed"] is False
    assert "dashboard" in record["filter_pipeline"]["padding_transient_behavior"]
