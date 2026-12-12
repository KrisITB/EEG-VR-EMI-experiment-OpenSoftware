"""D-102: the per-chunk computer read time and sample count are saved record-only."""

from __future__ import annotations

import csv
import logging
from pathlib import Path

import pytest

from eeg.protocols.continuous_writer import (
    CHUNK_READ_TIMES_COLUMNS,
    CHUNK_READ_TIMES_FILENAME,
    CHUNK_READ_TIMES_SCHEMA,
    ContinuousRunWriter,
)

pytestmark = pytest.mark.tier1


def _read(path: Path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[0], list(csv.reader(lines[1:]))


def test_sidecar_has_schema_line_header_and_one_row_per_chunk(tmp_path):
    writer = ContinuousRunWriter(tmp_path / "run")
    writer.open()
    for index in range(3):
        writer.write_chunk_read_time(
            read_time_s=100.0 + index * 0.05, sample_count=12 + index, sample_rate_hz=250,
            first_stamp_s=99.9 + index, last_stamp_s=100.0 + index, signal_state="NORMAL_EEG",
        )
    writer.close()
    schema_line, rows = _read(writer.chunk_read_times_path)
    assert writer.chunk_read_times_path.name == CHUNK_READ_TIMES_FILENAME
    assert schema_line.startswith("#") and CHUNK_READ_TIMES_SCHEMA in schema_line
    assert rows[0] == list(CHUNK_READ_TIMES_COLUMNS)
    assert [row[0] for row in rows[1:]] == ["0", "1", "2"]
    assert rows[2][CHUNK_READ_TIMES_COLUMNS.index("sample_count")] == "13"
    assert float(rows[1][CHUNK_READ_TIMES_COLUMNS.index("read_time_s")]) == 100.0


def test_io_failure_never_raises_and_disables_the_sidecar_only(tmp_path, caplog):
    writer = ContinuousRunWriter(tmp_path / "run")
    writer.open()

    class Broken:
        closed = False
        def write(self, *_):
            raise OSError("disk full")
        def flush(self):
            raise OSError("disk full")
        def close(self):
            pass

    writer._chunk_file = Broken()
    writer._chunk_writer = csv.writer(writer._chunk_file)
    with caplog.at_level(logging.ERROR):
        for _ in range(5):
            writer.write_chunk_read_time(
                read_time_s=1.0, sample_count=5, sample_rate_hz=250,
                first_stamp_s=1.0, last_stamp_s=1.02, signal_state="NORMAL_EEG",
            )
    assert sum("chunk read-time" in r.message for r in caplog.records) == 1
    assert writer.write_sample(1.0, [0.0] * 16) in (True, False)  # acquisition path still works
    writer.close()


def test_unopenable_sidecar_does_not_abort_open(tmp_path, monkeypatch):
    original = Path.open

    def fake_open(self, *args, **kwargs):
        if self.name == CHUNK_READ_TIMES_FILENAME:
            raise OSError("read-only")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    writer = ContinuousRunWriter(tmp_path / "run")
    writer.open()
    writer.write_chunk_read_time(
        read_time_s=1.0, sample_count=5, sample_rate_hz=250,
        first_stamp_s=1.0, last_stamp_s=1.02, signal_state="NORMAL_EEG",
    )
    writer.close()
