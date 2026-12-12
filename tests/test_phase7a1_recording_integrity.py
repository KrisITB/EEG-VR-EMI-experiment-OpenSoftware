from __future__ import annotations

import csv
import json
import time
from types import SimpleNamespace

from eeg.acquisition.recording_integrity import RecordingIntegrityWriter, build_sd_integrity_artifacts
from eeg.contracts.acquisition import RecordingQualityFlag
from eeg.contracts.path_authority import filesystem_path


def _read_csv(path):
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def test_valid_railed_values_are_stored_once_and_anomaly_has_no_full_values(tmp_path):
    writer = RecordingIntegrityWriter(tmp_path, queue_capacity=8)
    writer.open()
    values = [0.0] * 16
    values[2] = 190000.0
    assert writer.submit(1.0, values, source_sample_identity="packet-1", packet_counter=1)
    assert writer.submit(2.0, [0.0] * 16, source_sample_identity="packet-2", packet_counter=2)
    summary = writer.close()

    eeg = _read_csv(tmp_path / "continuous_eeg.csv")
    assert len(eeg) == 2
    assert float(eeg[0]["CH3"]) == 190000.0
    index = _read_csv(tmp_path / "recording_integrity" / "wireless_row_index.v1.csv")
    assert int(index[0]["quality_status_bitmask"]) & int(RecordingQualityFlag.RAILED)
    assert int(index[0]["rail_channel_mask"]) == 1 << 2
    anomalies = [json.loads(line) for line in (tmp_path / "recording_integrity" / "wireless_anomalies.v1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert anomalies[0]["anomaly_types"] == ["rail_episode_started"]
    assert anomalies[1]["anomaly_types"] == ["rail_episode_ended"]
    assert all("observed_values" not in item for item in anomalies)
    assert summary["railed_row_count"] == 1


def test_malformed_rows_are_excluded_but_keep_source_timeline_and_values(tmp_path):
    writer = RecordingIntegrityWriter(tmp_path)
    writer.open()
    assert writer.submit(1.0, [1.0] * 15, source_sample_identity="short")
    assert writer.submit(2.0, [0.0] * 16, source_sample_identity="valid")
    summary = writer.close()

    eeg = _read_csv(tmp_path / "continuous_eeg.csv")
    assert len(eeg) == 1
    index = _read_csv(tmp_path / "recording_integrity" / "wireless_row_index.v1.csv")
    assert [row["source_row_index"] for row in index] == ["0", "1"]
    assert index[0]["persisted_row_index"] == ""
    assert index[1]["persisted_row_index"] == "0"
    anomaly = json.loads((tmp_path / "recording_integrity" / "wireless_anomalies.v1.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert len(anomaly["observed_values"]) == 15
    assert summary["queue_capacity"] == 4096
    assert 1 <= summary["peak_queue_size"] <= summary["queue_capacity"]
    assert len(index) == 2


def test_summary_preserves_ranges_gaps_rails_and_marker_observation_digest(tmp_path):
    writer = RecordingIntegrityWriter(tmp_path)
    writer.open()
    assert writer.submit(2.0, [190001.0, 190002.0, *([0.0] * 14)], source_sample_identity="cycle-10", packet_counter=10)
    assert writer.submit(1.0, [0.0] * 16, source_sample_identity="cycle-12", packet_counter=12)
    assert writer.submit_marker_observation(SimpleNamespace(
        marker_byte=17,
        command_ordinal=3,
        authoritative_frame_index=20,
        expected_packet_group=SimpleNamespace(value="daisy"),
        wireless_packet_index=20,
        wireless_packet_counter=20,
        packet_production_timestamp_s=0.08,
        packet_delivery_timestamp_s=0.09,
        host_observation_timestamp_s=0.09,
        status="observed",
        dropped=False,
        missing=False,
    ), host_observation_timestamp_s=1024.09, host_clock_domain="lsl_local_clock.v1")
    summary = writer.close()
    assert summary["identity_range"] == {"first": "cycle-10", "last": "cycle-12"}
    assert summary["timestamp_range"]["minimum"] == 1.0
    assert summary["gap_summary"]["count"] == 1
    assert summary["rail_summary"]["observed_channel_masks"] == [3]
    assert summary["marker_byte_observation_count"] == 1
    assert "marker_observations" in summary["artifact_digests"]
    marker_observation = json.loads(
        (
            tmp_path
            / "recording_integrity"
            / "wireless_marker_observations.v1.jsonl"
        ).read_text(encoding="utf-8").strip()
    )
    assert marker_observation["host_observation_timestamp_s"] == 1024.09
    assert marker_observation["host_clock_domain"] == "lsl_local_clock.v1"
    anomalies = [json.loads(line) for line in (tmp_path / "recording_integrity" / "wireless_anomalies.v1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "unusual_rail_mask" in anomalies[0]["anomaly_types"]
    assert all("observed_values" not in item for item in anomalies)


def test_queue_saturation_fails_without_silent_success(tmp_path):
    failures = []
    writer = RecordingIntegrityWriter(tmp_path, queue_capacity=1, failure_callback=failures.append)
    # Do not start the worker: the second nonblocking submission deterministically saturates.
    started = time.perf_counter()
    assert writer.submit(1.0, [0.0] * 16)
    assert writer.submit(2.0, [0.0] * 16) is False
    elapsed = time.perf_counter() - started
    assert writer.failed is True
    assert writer.failure["code"] == "queue_saturation"
    assert failures == ["queue_saturation"]
    assert elapsed < 0.1
    assert writer.summary()["peak_queue_size"] == 1
    assert writer.summary()["queue_capacity"] == 1
    assert writer.submit(3.0, [0.0] * 16) is False
    assert failures == ["queue_saturation"]


def test_writer_failure_is_first_failure_latched_and_reported(tmp_path):
    failures = []
    (tmp_path / "continuous_eeg.csv").mkdir()
    writer = RecordingIntegrityWriter(tmp_path, failure_callback=failures.append)
    writer.open()
    summary = writer.close()
    assert summary["status"] == "failed"
    assert summary["failure"]["code"] == "writer_failure"
    assert failures == ["writer_failure"]


def test_sd_compact_index_keeps_rail_masks_without_duplicating_valid_values(tmp_path):
    source = tmp_path / "sd.csv"
    header = ["sample_index", "package_counter", *[f"ch_{i}" for i in range(1, 17)]]
    railed = ["0", "1", "190000", *(["0"] * 15)]
    normal = ["1", "2", *(["0"] * 16)]
    source.write_text(
        ",".join(header) + "\n" + ",".join(railed) + "\n" + ",".join(normal) + "\n",
        encoding="utf-8",
    )
    summary = build_sd_integrity_artifacts(source, tmp_path / "integrity")
    index = _read_csv(tmp_path / "integrity" / "sd_row_index.v1.csv")
    assert int(index[0]["rail_channel_mask"]) == 1
    anomalies = [json.loads(line) for line in (tmp_path / "integrity" / "sd_anomalies.v1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert anomalies[0]["anomaly_types"] == ["rail_episode_started"]
    assert "observed_values" not in anomalies[0]
    assert summary["railed_row_count"] == 1


def test_sd_integrity_artifacts_support_long_windows_staging_paths(tmp_path):
    source = tmp_path / "sd.csv"
    header = ["sample_index", "package_counter", *[f"ch_{i}" for i in range(1, 17)]]
    source.write_text(
        ",".join(header) + "\n" + ",".join(["0", "1", *(["0"] * 16)]) + "\n",
        encoding="utf-8",
    )
    destination = tmp_path.joinpath(*(["long-segment"] * 20), "recording_integrity")
    assert len(str(destination / "sd_row_index.v1.csv")) > 260

    summary = build_sd_integrity_artifacts(source, destination)

    assert summary["status"] == "complete"
    assert filesystem_path((destination / "sd_row_index.v1.csv").absolute()).is_file()


def test_sd_placeholder_and_bad_timestamp_are_expanded_but_not_scientific_rows(tmp_path):
    source = tmp_path / "sd.csv"
    header = ["sample_index", "package_counter", "timestamp", *[f"ch_{i}" for i in range(1, 17)], "placeholder"]
    rows = [
        ["0", "1", "2.0", *(["1"] * 16), "false"],
        ["1", "2", "2.0", *(["2"] * 16), "true"],
        ["2", "3", "not-a-time", *(["3"] * 16), "false"],
    ]
    source.write_text("\n".join(",".join(row) for row in [header, *rows]) + "\n", encoding="utf-8")
    summary = build_sd_integrity_artifacts(source, tmp_path / "integrity")
    index = _read_csv(tmp_path / "integrity" / "sd_row_index.v1.csv")
    assert [row["persisted_row_index"] for row in index] == ["0", "", ""]
    assert summary["persisted_scientific_row_count"] == 1
    anomalies = [json.loads(line) for line in (tmp_path / "integrity" / "sd_anomalies.v1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "placeholder_compatibility_row" in anomalies[0]["anomaly_types"]
    assert "parse_failure" in anomalies[1]["anomaly_types"]
    assert all("observed_values" in item for item in anomalies)
