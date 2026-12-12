from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from eeg.testing.synthetic_source import (
    SYNTHETIC_SOURCE_POLICY_ID,
    condition_generator,
    conformance_summary,
    load_replay_spec,
    publish_synthetic_source,
    source_mapping_status,
    verify_synthetic_source,
)
from emulators.acquisition import AuthoritativeFrameBatch
from emulators.cyton_wireless import BoardGroup, CytonDaisyWirelessDeriver
from emulators.openbci import SyntheticOpenBCIBoard
from emulators.provisional_sd import provisional_sd_rows_from_batch
from emulators.signal_path import alias_coordinate_hz


SEQUENCE = [72, 80, 90, 120] * 24


def test_source_publication_is_sealed_replayable_and_creates_no_attempt_or_bundle(tmp_path):
    root = tmp_path / "data"
    ref = publish_synthetic_source(root, seed=101, run_slot=1, sequence=SEQUENCE)
    assert verify_synthetic_source(ref) == ref
    manifest = json.loads((Path(ref.path) / "synthetic_source.v1.json").read_text(encoding="utf-8"))
    assert manifest["policy_id"] == SYNTHETIC_SOURCE_POLICY_ID
    assert manifest["creates_acquisition_attempt"] is False
    assert manifest["creates_run_bundle"] is False
    assert not (root / "acquisition").exists()
    assert not list(root.rglob("bundle_revisions"))
    reused = publish_synthetic_source(root, seed=101, run_slot=1, sequence=SEQUENCE)
    assert reused == ref


def test_source_policy_retains_complete_timeline_truth_and_known_absences(tmp_path):
    ref = publish_synthetic_source(tmp_path, seed=102, run_slot=2, sequence=SEQUENCE)
    spec = load_replay_spec(ref)
    truth = json.loads((Path(ref.path) / "synthetic_truth.v1.json").read_text(encoding="utf-8"))["rows"]
    assert len(spec["condition_timeline"]) == 96
    assert len(truth) == 96 * 3 * 16
    assert "wireless_only_alias_sinusoids" in spec["physical_source"]["known_deliberately_absent_components"]
    assert spec["hardware_validation_claim"] is False
    assert spec["adc_count_model"]["modeled"] is False


@pytest.fixture(params=["declared", "nominal"])
def declared_record_mode(request, tmp_path, monkeypatch):
    """E2 (fix lane, 2026-11-29): the committed declared record ("declared"), and the same
    record forced to nominal rates with factor 1 ("nominal"), where the pre-F literals hold."""

    if request.param == "nominal":
        from eeg.analysis import declared_rates as loader

        record = json.loads(Path(loader.RECORD_PATH).read_text(encoding="utf-8"))
        record["rates_hz"] = {label: float(label) for label in record["rates_hz"]}
        record["board_to_computer"] = {**record["board_to_computer"], "factor": 1.0}
        record.pop("record_digest", None)
        record["record_digest"] = loader.record_digest_of(record)
        path = tmp_path / "nominal_declared_display_rates.v1.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        monkeypatch.setattr(loader, "RECORD_PATH", path)
        assert loader.load_declared_rates().factor == 1.0
    return request.param


def test_continuous_physical_components_are_sampled_before_path_aliasing(tmp_path, declared_record_mode):
    from eeg.analysis.declared_rates import load_declared_rates

    ref = publish_synthetic_source(tmp_path / "source", seed=103, run_slot=3, sequence=SEQUENCE)
    nominal = {72: (53, 72), 80: (45, 80), 90: (35, 90), 120: (5, 120)}
    for label, (nominal_wireless_hz, nominal_sd_hz) in nominal.items():
        declared_hz = load_declared_rates().rate_hz(label)  # the physical tone: the declared rate (board clock)
        wireless_hz = alias_coordinate_hz(declared_hz, 125)
        sd_hz = alias_coordinate_hz(declared_hz, 250)
        if declared_record_mode == "nominal":
            assert (declared_hz, wireless_hz, sd_hz) == (float(label), nominal_wireless_hz, nominal_sd_hz)
        generator = condition_generator(ref, label)
        component = next(
            item for item in generator.components
            if item.family == "refresh" and item.harmonic_order == 1
        )
        assert component.physical_frequency_hz == pytest.approx(declared_hz, abs=1e-9)
        assert alias_coordinate_hz(component.physical_frequency_hz, 125) == pytest.approx(wireless_hz, abs=1e-9)
        assert alias_coordinate_hz(component.physical_frequency_hz, 250) == pytest.approx(sd_hz, abs=1e-9)
        assert all(
            abs(item.physical_frequency_hz - wireless_hz) > 1e-9
            for item in generator.components if item.family == "refresh"
        )


def test_sd_and_wireless_share_exact_authoritative_samples_and_group_mapping(tmp_path):
    ref = publish_synthetic_source(tmp_path, seed=104, run_slot=4, sequence=SEQUENCE)
    generator = condition_generator(ref, 90)
    authoritative = generator.generate_frames(start_index=0, frame_count=21)
    sd_rows = provisional_sd_rows_from_batch(authoritative)
    assert np.array_equal(
        np.asarray([row.channel_values_uv for row in sd_rows]).T,
        authoritative.values_uv,
    )
    wireless = CytonDaisyWirelessDeriver(generator).derive_rows(start_cycle=0, cycle_count=10)
    for row_index, row in enumerate(wireless.rows):
        assert row.cyton_source_indices == (2 * row_index, 2 * row_index + 1)
        assert row.daisy_source_indices == (2 * row_index + 1, 2 * row_index + 2)
        assert row.daisy_board_timestamp_s - row.cyton_board_timestamp_s == pytest.approx(0.004)
        expected_cyton = authoritative.values_uv[:8, 2 * row_index:2 * row_index + 2].mean(axis=1)
        expected_daisy = authoritative.values_uv[8:, 2 * row_index + 1:2 * row_index + 3].mean(axis=1)
        assert np.array_equal(wireless.values_uv[:8, row_index], expected_cyton)
        assert np.array_equal(wireless.values_uv[8:, row_index], expected_daisy)
    assert [packet.board_group for packet in wireless.packets[:4]] == [
        BoardGroup.CYTON, BoardGroup.DAISY, BoardGroup.CYTON, BoardGroup.DAISY,
    ]


@pytest.mark.parametrize("frequency", [5, 35, 45, 50, 53, 72, 80, 90, 120])
def test_adjacent_average_matches_independent_golden_transfer(frequency):
    indexes = np.arange(20_000, dtype=np.float64)
    source = np.sin(2 * np.pi * frequency * indexes / 250.0)
    averaged = (source[0::2][:-1] + source[1::2][:-1]) / 2.0
    midpoint_times = (indexes[0::2][:-1] + 0.5) / 250.0
    basis_sin = np.sin(2 * np.pi * frequency * midpoint_times)
    basis_cos = np.cos(2 * np.pi * frequency * midpoint_times)
    measured = math.hypot(
        2 * float(np.dot(averaged, basis_sin)) / len(averaged),
        2 * float(np.dot(averaged, basis_cos)) / len(averaged),
    )
    golden = abs(math.cos(math.pi * frequency / 250.0))
    assert measured == pytest.approx(golden, abs=2e-4)
    if frequency == 120:
        assert measured < 0.07


def test_complete_h1_h3_registry_conformance_and_deterministic_replay(tmp_path):
    ref = publish_synthetic_source(tmp_path, seed=105, run_slot=5, sequence=SEQUENCE)
    result = conformance_summary(ref)
    assert result["hardware_model_conformance"] is True
    assert result["hardware_validation"] is False
    assert result["source_sample_mapping_complete"] is True
    assert result["byte_replay_equal"] is True
    assert len(result["alias_coordinate_checks"]) == 12
    assert all(item["passed"] for item in result["alias_coordinate_checks"])


@pytest.mark.tier3
def test_complete_h1_h3_registry_is_observed_through_both_sample_paths():
    class FrozenPhysicalGenerator:
        def __init__(self, physical_hz: float):
            self.physical_hz = physical_hz

        def generate_frames(self, *, start_index: int, frame_count: int):
            indexes = np.arange(start_index, start_index + frame_count, dtype=np.float64)
            values = np.sin(2 * np.pi * self.physical_hz * indexes / 250.0)
            return AuthoritativeFrameBatch(
                model_version="golden-physical-source",
                ads_model_version="not-applied-in-independent-golden",
                adjacent_average_model_version="production-deriver-under-test",
                start_index=start_index,
                sample_rate_hz=250.0,
                channel_order=tuple(f"CH{channel:02d}" for channel in range(1, 17)),
                component_order=(f"physical-{self.physical_hz:g}",),
                values_uv=np.tile(values, (16, 1)),
            )

    def measured_coordinate(values: np.ndarray, sample_rate: float) -> float:
        spectrum = np.abs(np.fft.rfft(values))
        return float(np.fft.rfftfreq(len(values), 1.0 / sample_rate)[int(np.argmax(spectrum[1:])) + 1])

    for condition in (72, 80, 90, 120):
        for harmonic_order in (1, 2, 3):
            physical = float(condition * harmonic_order)
            generator = FrozenPhysicalGenerator(physical)
            authoritative = generator.generate_frames(start_index=0, frame_count=25_001)
            wireless = CytonDaisyWirelessDeriver(generator).derive_rows(
                start_cycle=0, cycle_count=12_500,
            )
            assert measured_coordinate(authoritative.values_uv[0, :-1], 250.0) == pytest.approx(
                alias_coordinate_hz(physical, 250.0), abs=0.011,
            )
            assert measured_coordinate(wireless.values_uv[0], 125.0) == pytest.approx(
                alias_coordinate_hz(physical, 125.0), abs=0.011,
            )
            measured_gain = math.sqrt(2.0) * float(np.std(wireless.values_uv[0]))
            assert measured_gain == pytest.approx(
                abs(math.cos(math.pi * physical / 250.0)), abs=2e-4,
            )


def test_historical_source_mapping_is_not_reconstructed():
    assert source_mapping_status({"policy_id": SYNTHETIC_SOURCE_POLICY_ID, "authoritative_replay": "replay.json"}) == "available"
    assert source_mapping_status({"policy_id": "historical.emulator.v0"}) == "historical_source_mapping_unavailable"


def test_clock_drift_and_jitter_change_evaluation_times_not_posthoc_labels(tmp_path):
    ref = publish_synthetic_source(
        tmp_path, seed=106, run_slot=6, sequence=SEQUENCE,
        clock_profile={"drift_ppm": 100.0, "jitter_amplitude_us": 25.0},
    )
    batch = condition_generator(ref, 72).generate_frames(start_index=0, frame_count=1000)
    nominal = np.arange(1000) / 250.0
    assert not np.array_equal(batch.actual_board_time_s, nominal)
    nominal_ref = publish_synthetic_source(tmp_path / "nominal", seed=106, run_slot=6, sequence=SEQUENCE)
    nominal_batch = condition_generator(nominal_ref, 72).generate_frames(start_index=0, frame_count=1000)
    assert not np.array_equal(batch.values_uv, nominal_batch.values_uv)


def test_marker_aux_operations_do_not_change_normal_eeg_values(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path, seed=107)
    board.set_vr_emulator_active(True)
    board.set_condition(visual_state="WHITE", rate_hz=90)
    before = board.generate_authoritative_batch(start_index=0, frame_count=8)
    board.enter_marker_mode()
    board.queue_marker_byte(17, scheduled_frame_index=3)
    after = board.generate_authoritative_batch(start_index=0, frame_count=8)
    assert np.array_equal(before.values_uv, after.values_uv)
    assert after.marker_frames[3].marker_byte == 17
