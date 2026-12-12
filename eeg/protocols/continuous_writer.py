"""``ContinuousRunWriter`` -- buffered continuous EEG/marker CSV writer for
one protocol run.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
"""

from __future__ import annotations

import csv
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from eeg.acquisition.recording_integrity import RecordingIntegrityWriter
from eeg.research_provenance import is_simple_run_manifest


logger = logging.getLogger(__name__)

#: (record only) one row per live chunk, saved beside the Run's other raw host files.
#: Nothing in QC or analysis reads it; the existing files and their hashes are unaffected.
CHUNK_READ_TIMES_FILENAME = "chunk_read_times.v1.csv"
CHUNK_READ_TIMES_SCHEMA = "chunk_read_times.v1"
CHUNK_READ_TIMES_COLUMNS = (
    "chunk_index", "read_time_s", "sample_count", "sample_rate_hz",
    "first_stamp_s", "last_stamp_s", "signal_state",
)
_CHUNK_FLUSH_EVERY_ROWS = 64


class ContinuousRunWriter:
    """
    Owns continuous EEG and marker CSV handles for one protocol run.

    This class provides a buffered interface to write streaming LSL data
    (both time-series EEG samples and discrete event markers) directly
    to disk in a structured CSV format.
    """

    def __init__(self, run_dir: Path, *, failure_callback=None) -> None:
        """
        Initializes the writer with the target directory.

        Parameters
        ----------
        run_dir : Path
            The directory where the continuous_eeg.csv and lsl_markers.csv
            files will be created.
        """
        self.attempt_dir = Path(run_dir)
        simple = is_simple_run_manifest(self.attempt_dir)
        self.run_dir = self.attempt_dir / "raw" / "wireless" if simple else self.attempt_dir
        self.eeg_path = self.run_dir / "continuous_eeg.csv"
        self.marker_path = (
            self.attempt_dir / "raw" / "host_events" / "lsl_markers.csv"
            if simple else self.run_dir / "lsl_markers.csv"
        )
        self._eeg_file = None
        self._marker_file = None
        self._eeg_writer: Optional[csv.writer] = None
        self._marker_writer: Optional[csv.writer] = None
        self._sample_rows_since_flush = 0
        self.chunk_read_times_path = self.marker_path.parent / CHUNK_READ_TIMES_FILENAME
        self._chunk_file = None
        self._chunk_writer: Optional[csv.writer] = None
        self._chunk_index = 0
        self._chunk_failed = False
        self._chunk_rows_since_flush = 0
        self._integrity = RecordingIntegrityWriter(
            self.run_dir, source_name="wireless", failure_callback=failure_callback
        )

    def open(self) -> None:
        """
        Opens the file handles and writes the CSV headers.

        This sets up the file streams and prepares them to receive
        samples and markers.
        """
        # Ensure the run directory exists
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)
        
        # Open files in append/write mode
        self._integrity.open()
        self._eeg_file = None
        self._marker_file = self.marker_path.open("w", newline="", encoding="utf-8")
        self._eeg_writer = None
        self._marker_writer = csv.writer(self._marker_file)
        
        # Write headers based on the defined number of EEG channels
        self._marker_writer.writerow(["lsl_timestamp", "local_time", "marker"])
        self._open_chunk_read_times()

    def _open_chunk_read_times(self) -> None:
        """open the record-only sidecar; a failure is logged and never aborts the Run."""
        try:
            self._chunk_file = self.chunk_read_times_path.open("w", newline="", encoding="utf-8")
            self._chunk_file.write(
                f"# schema_version={CHUNK_READ_TIMES_SCHEMA}; one row per live chunk; read_time_s is "
                "the LSL local_clock() value at the board read (the chunk_end_ts of the live stamp chain); "
                "first_stamp_s/last_stamp_s are the live stamps written for the chunk; record only, "
                "nothing checks these values (D-102)\n"
            )
            self._chunk_writer = csv.writer(self._chunk_file)
            self._chunk_writer.writerow(CHUNK_READ_TIMES_COLUMNS)
        except (OSError, ValueError) as exc:
            self._disable_chunk_read_times(exc)

    def _disable_chunk_read_times(self, exc: Exception) -> None:
        if not self._chunk_failed:
            logger.error("chunk read-time sidecar disabled (acquisition continues): %s", exc)
        self._chunk_failed = True
        handle, self._chunk_file, self._chunk_writer = self._chunk_file, None, None
        try:
            if handle is not None:
                handle.close()
        except (OSError, ValueError):
            pass

    def write_chunk_read_time(
        self,
        *,
        read_time_s: float,
        sample_count: int,
        sample_rate_hz: float,
        first_stamp_s: float,
        last_stamp_s: float,
        signal_state: str,
    ) -> None:
        """buffer one row for a live chunk. Never raises, never blocks on more than a buffered write."""
        if self._chunk_writer is None:
            return
        try:
            self._chunk_writer.writerow([
                self._chunk_index, repr(float(read_time_s)), int(sample_count), repr(float(sample_rate_hz)),
                repr(float(first_stamp_s)), repr(float(last_stamp_s)), str(signal_state),
            ])
            self._chunk_index += 1
            self._chunk_rows_since_flush += 1
            if self._chunk_rows_since_flush >= _CHUNK_FLUSH_EVERY_ROWS:
                self._chunk_rows_since_flush = 0
                self._chunk_file.flush()
        except Exception as exc:  # noqa: BLE001 -- a record-only sidecar must never end acquisition
            self._disable_chunk_read_times(exc)

    def write_sample(
        self,
        ts: float,
        sample: list[float],
        *,
        source_sample_identity: str | None = None,
        packet_counter: int | None = None,
    ) -> bool:
        """
        Writes a single EEG sample row to the CSV.

        Parameters
        ----------
        ts : float
            The LSL timestamp corresponding to the sample.
        sample : list[float]
            The list of channel values.
        """
        return self._integrity.submit(
            ts,
            sample,
            source_sample_identity=source_sample_identity,
            packet_counter=packet_counter,
        )

    def submit_marker_observation(
        self,
        observation: object,
        *,
        host_observation_timestamp_s: float | None = None,
        host_clock_domain: str | None = None,
    ) -> bool:
        return self._integrity.submit_marker_observation(
            observation,
            host_observation_timestamp_s=host_observation_timestamp_s,
            host_clock_domain=host_clock_domain,
        )

    def write_marker(self, ts: float, marker: str) -> None:
        """
        Writes a single string marker to the markers CSV.

        Parameters
        ----------
        ts : float
            The LSL timestamp corresponding to the event.
        marker : str
            The text description or serialized payload of the marker.
        """
        if self._marker_writer is None:
            return
            
        # Write the marker with a local wall-clock timestamp alongside the LSL timestamp
        self._marker_writer.writerow([ts, datetime.now().isoformat(), marker])
        if self._marker_file is not None:
            self._marker_file.flush()  # Always flush markers immediately

    def close(self) -> None:
        """
        Safely closes the file handles.
        """
        for handle_name in ("_eeg_file", "_marker_file"):
            handle = getattr(self, handle_name)
            if handle is not None and not handle.closed:
                handle.close()
            setattr(self, handle_name, None)
        self._eeg_writer = None
        self._marker_writer = None
        if self._chunk_file is not None:
            try:
                self._chunk_file.close()
            except (OSError, ValueError) as exc:
                logger.error("chunk read-time sidecar close failed: %s", exc)
            self._chunk_file = None
        self._chunk_writer = None
        self._integrity.close()

    @property
    def integrity_summary(self) -> dict:
        return self._integrity.summary()


