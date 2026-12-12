"""Bounded recording sink with compact indexes and expanded anomalies."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import queue
import threading
import uuid
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from eeg.contracts.acquisition import RECORDING_ROW_INDEX_SCHEMA, RecordingQualityFlag
from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.path_authority import filesystem_path
from eeg.rail_detection import RAILED_UV_THRESHOLD, rail_channel_mask

from .io import atomic_write_json
from .openbci_sd import inspect_openbci_cyton_daisy_sd

logger = logging.getLogger("eeg-vr-emi")


NUM_EEG_CHANNELS = 16
INDEX_FIELDS = (
    "source_row_index",
    "source_line_number",
    "persisted_row_index",
    "source_sample_identity",
    "packet_counter",
    "source_timestamp",
    "observed_channel_count",
    "quality_status_bitmask",
    "rail_channel_mask",
    "discontinuity_id",
    "anomaly_record_id",
    "aux_word_count",
    "marker_byte",
    "terminal_partial",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class _IngressRow:
    source_row_index: int
    timestamp: float
    raw_values: tuple[object, ...]
    numeric_values: tuple[float, ...] | None
    source_sample_identity: str
    packet_counter: int | None
    flags: int
    rail_mask: int
    discontinuity_id: int | None
    anomaly_record_id: str | None


@dataclass(frozen=True)
class _MarkerObservation:
    payload: dict


class RecordingIntegrityWriter:
    """Serialize scientific rows and integrity evidence off the callback."""

    def __init__(
        self,
        run_dir: str | Path,
        *,
        source_name: str = "wireless",
        queue_capacity: int = 4096,
        failure_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.run_dir = Path(run_dir)
        self.source_name = str(source_name)
        self.integrity_dir = self.run_dir / "recording_integrity"
        self.index_path = self.integrity_dir / f"{self.source_name}_row_index.v1.csv"
        self.anomaly_path = self.integrity_dir / f"{self.source_name}_anomalies.v1.jsonl"
        self.summary_path = self.integrity_dir / f"{self.source_name}_summary.v1.json"
        self.eeg_path = self.run_dir / "continuous_eeg.csv"
        self._queue: queue.Queue[_IngressRow | _MarkerObservation | None] = queue.Queue(maxsize=max(1, int(queue_capacity)))
        self._failure_callback = failure_callback
        self._state_lock = threading.Lock()
        self._source_rows = 0
        self._persisted_rows = 0
        self._anomaly_count = 0
        self._malformed_count = 0
        self._nonfinite_row_count = 0
        self._railed_row_count = 0
        self._rail_transition_count = 0
        self._marker_observation_count = 0
        self._last_rail_mask = 0
        self._last_timestamp: float | None = None
        self._last_packet_counter: int | None = None
        self._first_source_identity: str | None = None
        self._last_source_identity: str | None = None
        self._first_timestamp: float | None = None
        self._timestamp_min: float | None = None
        self._timestamp_max: float | None = None
        self._first_packet_counter: int | None = None
        self._gap_summaries: list[dict] = []
        self._rail_masks_seen: set[int] = set()
        self._discontinuity_counter = 0
        self._failure: dict | None = None
        self._peak_queue_size = 0
        self._completed_summary: dict | None = None
        self._closed = False
        self._thread = threading.Thread(target=self._worker, name=f"{self.source_name}-integrity", daemon=True)
        self._event_loop = None

    def open(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.integrity_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None
        self._thread.start()

    @property
    def failed(self) -> bool:
        return self._failure is not None

    @property
    def failure(self) -> dict | None:
        return dict(self._failure) if self._failure else None

    def submit(
        self,
        timestamp: float,
        values: Iterable[object],
        *,
        source_sample_identity: str | None = None,
        packet_counter: int | None = None,
        placeholder_compatibility: bool = False,
        parse_failure: bool = False,
        mapping_conflict: bool = False,
    ) -> bool:
        if self._closed or self.failed:
            return False
        raw = tuple(values)
        with self._state_lock:
            source_index = self._source_rows
            self._source_rows += 1
            flags = RecordingQualityFlag(0)
            anomaly = False
            numeric: tuple[float, ...] | None = None
            if len(raw) < NUM_EEG_CHANNELS:
                flags |= RecordingQualityFlag.SHORT_CHANNEL_ROW
                anomaly = True
            elif len(raw) > NUM_EEG_CHANNELS:
                flags |= RecordingQualityFlag.MAPPING_CONFLICT
                anomaly = True
            else:
                try:
                    numeric = tuple(float(value) for value in raw)
                except (TypeError, ValueError):
                    flags |= RecordingQualityFlag.NONNUMERIC
                    anomaly = True
                if numeric is not None and any(not math.isfinite(value) for value in numeric):
                    flags |= RecordingQualityFlag.NONFINITE
                    anomaly = True
                    self._nonfinite_row_count += 1
                    numeric = None

            if placeholder_compatibility:
                flags |= RecordingQualityFlag.PLACEHOLDER_COMPATIBILITY
                anomaly = True
                numeric = None
            if parse_failure:
                flags |= RecordingQualityFlag.PARSE_FAILURE
                anomaly = True
                numeric = None
            if mapping_conflict:
                flags |= RecordingQualityFlag.MAPPING_CONFLICT
                anomaly = True
                numeric = None

            rail_mask = 0
            if numeric is not None:
                flags |= RecordingQualityFlag.VALID
                rail_mask = rail_channel_mask(numeric)
                if rail_mask:
                    flags |= RecordingQualityFlag.RAILED
                    self._railed_row_count += 1

            ts = float(timestamp)
            identity = str(source_sample_identity or f"{self.source_name}:{source_index}")
            if self._first_source_identity is None:
                self._first_source_identity = identity
                self._first_timestamp = ts
            self._last_source_identity = identity
            self._timestamp_min = ts if self._timestamp_min is None else min(self._timestamp_min, ts)
            self._timestamp_max = ts if self._timestamp_max is None else max(self._timestamp_max, ts)
            if self._last_timestamp is not None:
                if ts == self._last_timestamp:
                    flags |= RecordingQualityFlag.DUPLICATE_TIMESTAMP
                    anomaly = True
                elif ts < self._last_timestamp:
                    flags |= RecordingQualityFlag.DECREASING_TIMESTAMP
                    anomaly = True
            self._last_timestamp = ts

            discontinuity_id = None
            if packet_counter is not None and self._last_packet_counter is not None:
                expected = (self._last_packet_counter + 1) % 256
                if int(packet_counter) != expected:
                    flags |= RecordingQualityFlag.PACKET_GAP
                    self._discontinuity_counter += 1
                    discontinuity_id = self._discontinuity_counter
                    anomaly = True
                    self._gap_summaries.append({
                        "discontinuity_id": discontinuity_id,
                        "source_sample_identity": identity,
                        "expected_packet_counter": expected,
                        "observed_packet_counter": int(packet_counter),
                    })
            if packet_counter is not None:
                if self._first_packet_counter is None:
                    self._first_packet_counter = int(packet_counter)
                self._last_packet_counter = int(packet_counter)

            rail_transition = rail_mask != self._last_rail_mask
            if rail_transition:
                self._rail_transition_count += 1
                anomaly = True
            self._last_rail_mask = rail_mask
            if rail_mask:
                self._rail_masks_seen.add(rail_mask)
            anomaly_id = f"{self.source_name}-anomaly-{uuid.uuid4().hex}" if anomaly else None
            item = _IngressRow(
                source_row_index=source_index,
                timestamp=ts,
                raw_values=raw,
                numeric_values=numeric,
                source_sample_identity=identity,
                packet_counter=int(packet_counter) if packet_counter is not None else None,
                flags=int(flags),
                rail_mask=rail_mask,
                discontinuity_id=discontinuity_id,
                anomaly_record_id=anomaly_id,
            )
        try:
            self._queue.put_nowait(item)
            with self._state_lock:
                self._peak_queue_size = max(self._peak_queue_size, self._queue.qsize())
            return True
        except queue.Full:
            self._fail(
                "queue_saturation",
                source_row_index=source_index,
                source_sample_identity=item.source_sample_identity,
                queue_capacity=self._queue.maxsize,
            )
            return False

    def close(self) -> dict:
        if self._closed:
            return self.summary()
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=30.0)
        if self._thread.is_alive():
            self._fail("writer_shutdown_timeout")
        return self.summary()

    def submit_marker_observation(
        self,
        observation: object,
        *,
        host_observation_timestamp_s: float | None = None,
        host_clock_domain: str | None = None,
    ) -> bool:
        if self._closed or self.failed:
            return False
        group = getattr(observation, "expected_packet_group", None)
        observed_timestamp = (
            host_observation_timestamp_s
            if host_observation_timestamp_s is not None
            else getattr(observation, "host_observation_timestamp_s", None)
        )
        observed_clock_domain = (
            str(host_clock_domain)
            if host_clock_domain
            else str(
                getattr(
                    observation,
                    "host_clock_domain",
                    "emulator_board_delivery_clock.v1",
                )
            )
        )
        payload = {
            "schema_version": "wireless_marker_byte_observation.v1",
            "marker_byte": int(getattr(observation, "marker_byte")),
            "command_ordinal": int(getattr(observation, "command_ordinal")),
            "authoritative_frame_index": int(getattr(observation, "authoritative_frame_index")),
            "expected_packet_group": str(getattr(group, "value", group)),
            "wireless_packet_index": int(getattr(observation, "wireless_packet_index")),
            "wireless_packet_counter": int(getattr(observation, "wireless_packet_counter")),
            "packet_production_timestamp_s": float(getattr(observation, "packet_production_timestamp_s")),
            "packet_delivery_timestamp_s": float(getattr(observation, "packet_delivery_timestamp_s")),
            "host_observation_timestamp_s": observed_timestamp,
            "host_clock_domain": observed_clock_domain,
            "status": str(getattr(observation, "status", "observed")),
            "dropped": bool(getattr(observation, "dropped", False)),
            "missing": bool(getattr(observation, "missing", False)),
        }
        try:
            self._queue.put_nowait(_MarkerObservation(payload))
            with self._state_lock:
                self._peak_queue_size = max(self._peak_queue_size, self._queue.qsize())
            return True
        except queue.Full:
            self._fail(
                "queue_saturation",
                source_sample_identity=f"wireless-marker:{payload['command_ordinal']}",
                queue_capacity=self._queue.maxsize,
            )
            return False

    def summary(self) -> dict:
        if self._completed_summary is not None:
            return dict(self._completed_summary)
        return {
            "schema_version": "recording_integrity_summary.v1",
            "row_index_schema": RECORDING_ROW_INDEX_SCHEMA,
            "source": self.source_name,
            "queue_capacity": self._queue.maxsize,
            "peak_queue_size": self._peak_queue_size,
            "source_row_count": self._source_rows,
            "persisted_scientific_row_count": self._persisted_rows,
            "malformed_row_count": self._malformed_count,
            "nonfinite_row_count": self._nonfinite_row_count,
            "anomaly_count": self._anomaly_count,
            "railed_row_count": self._railed_row_count,
            "rail_transition_count": self._rail_transition_count,
            "marker_byte_observation_count": self._marker_observation_count,
            "discontinuity_count": self._discontinuity_counter,
            "status": "failed" if self.failed else "complete",
            "failure": self.failure,
            "identity_range": {
                "first": self._first_source_identity,
                "last": self._last_source_identity,
            },
            "timestamp_range": {
                "first": self._first_timestamp,
                "last": self._last_timestamp,
                "minimum": self._timestamp_min,
                "maximum": self._timestamp_max,
            },
            "packet_counter_range": {
                "first": self._first_packet_counter,
                "last": self._last_packet_counter,
            },
            "gap_summary": {
                "count": self._discontinuity_counter,
                "discontinuities": list(self._gap_summaries),
            },
            "rail_summary": {
                "railed_row_count": self._railed_row_count,
                "transition_count": self._rail_transition_count,
                "observed_channel_masks": sorted(self._rail_masks_seen),
            },
        }

    def _worker(self) -> None:
        try:
            with (
                self.eeg_path.open("w", newline="", encoding="utf-8") as eeg_handle,
                self.index_path.open("w", newline="", encoding="utf-8") as index_handle,
                self.anomaly_path.open("w", encoding="utf-8") as anomaly_handle,
                (self.integrity_dir / "wireless_marker_observations.v1.jsonl").open("w", encoding="utf-8") as marker_handle,
            ):
                eeg_writer = csv.writer(eeg_handle)
                index_writer = csv.DictWriter(index_handle, fieldnames=INDEX_FIELDS)
                eeg_writer.writerow(["lsl_timestamp"] + [f"CH{i}" for i in range(1, 17)])
                index_writer.writeheader()
                previous_rail_mask = 0
                seen_unusual_rail_masks = set()
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    if isinstance(item, _MarkerObservation):
                        marker_handle.write(json.dumps(item.payload, separators=(",", ":"), ensure_ascii=False) + "\n")
                        self._marker_observation_count += 1
                        continue
                    persisted_index = None
                    if item.numeric_values is not None and len(item.numeric_values) == NUM_EEG_CHANNELS:
                        persisted_index = self._persisted_rows
                        eeg_writer.writerow([item.timestamp, *item.numeric_values])
                        self._persisted_rows += 1
                    else:
                        self._malformed_count += 1

                    index_writer.writerow({
                        "source_row_index": item.source_row_index,
                        "persisted_row_index": "" if persisted_index is None else persisted_index,
                        "source_sample_identity": item.source_sample_identity,
                        "packet_counter": "" if item.packet_counter is None else item.packet_counter,
                        "source_timestamp": item.timestamp,
                        "observed_channel_count": len(item.raw_values),
                        "quality_status_bitmask": item.flags,
                        "rail_channel_mask": item.rail_mask,
                        "discontinuity_id": "" if item.discontinuity_id is None else item.discontinuity_id,
                        "anomaly_record_id": item.anomaly_record_id or "",
                    })

                    unusual_rail_mask = bool(
                        item.rail_mask
                        and item.rail_mask.bit_count() > 1
                        and item.rail_mask not in seen_unusual_rail_masks
                    )
                    if unusual_rail_mask:
                        seen_unusual_rail_masks.add(item.rail_mask)
                    anomaly = self._anomaly_for(item, previous_rail_mask, unusual_rail_mask)
                    previous_rail_mask = item.rail_mask
                    if anomaly is not None:
                        anomaly_handle.write(json.dumps(anomaly, separators=(",", ":"), ensure_ascii=False) + "\n")
                        self._anomaly_count += 1
                    if self._persisted_rows % 250 == 0:
                        eeg_handle.flush()
                        index_handle.flush()
                        anomaly_handle.flush()

                if self._failure is not None:
                    anomaly_handle.write(json.dumps({
                        "schema_version": "recording_integrity_anomaly.v1",
                        "anomaly_type": self._failure["code"],
                        "recorded_at": _now(),
                        **self._failure,
                    }, separators=(",", ":")) + "\n")
                    self._anomaly_count += 1
        except Exception as exc:  # pragma: no cover - exercised by injected failures
            self._fail("writer_failure", error_type=type(exc).__name__, message=str(exc))
        finally:
            summary = self.summary()
            artifacts = {}
            for key, path in (
                ("scientific_recording", self.eeg_path),
                ("row_index", self.index_path),
                ("anomalies", self.anomaly_path),
                ("marker_observations", self.integrity_dir / "wireless_marker_observations.v1.jsonl"),
            ):
                if path.is_file():
                    artifacts[key] = {"path": path.relative_to(self.run_dir).as_posix(), "digest": file_sha256(path)}
            summary["artifact_digests"] = artifacts
            summary["completed_at"] = _now()
            atomic_write_json(self.summary_path, summary)
            self._completed_summary = dict(summary)

    def _anomaly_for(
        self,
        item: _IngressRow,
        previous_rail_mask: int,
        unusual_rail_mask: bool = False,
    ) -> dict | None:
        flags = RecordingQualityFlag(item.flags)
        anomaly_types = []
        if flags & RecordingQualityFlag.SHORT_CHANNEL_ROW:
            anomaly_types.append("short_channel_row")
        if flags & RecordingQualityFlag.NONNUMERIC:
            anomaly_types.append("nonnumeric_values")
        if flags & RecordingQualityFlag.NONFINITE:
            anomaly_types.append("nonfinite_values")
        if flags & RecordingQualityFlag.DUPLICATE_TIMESTAMP:
            anomaly_types.append("duplicate_timestamp")
        if flags & RecordingQualityFlag.DECREASING_TIMESTAMP:
            anomaly_types.append("decreasing_timestamp")
        if flags & RecordingQualityFlag.PACKET_GAP:
            anomaly_types.append("packet_gap")
        if flags & RecordingQualityFlag.PLACEHOLDER_COMPATIBILITY:
            anomaly_types.append("placeholder_compatibility_row")
        if flags & RecordingQualityFlag.PARSE_FAILURE:
            anomaly_types.append("parse_failure")
        if flags & RecordingQualityFlag.MAPPING_CONFLICT:
            anomaly_types.append("mapping_conflict")
        if item.rail_mask != previous_rail_mask:
            anomaly_types.append(
                "rail_episode_started" if previous_rail_mask == 0 else
                "rail_episode_ended" if item.rail_mask == 0 else
                "rail_mask_changed"
            )
        if unusual_rail_mask:
            anomaly_types.append("unusual_rail_mask")
        if not anomaly_types:
            return None
        malformed = item.numeric_values is None
        result = {
            "schema_version": "recording_integrity_anomaly.v1",
            "anomaly_record_id": item.anomaly_record_id,
            "anomaly_types": anomaly_types,
            "source": self.source_name,
            "source_row_index": item.source_row_index,
            "source_sample_identity": item.source_sample_identity,
            "source_timestamp": item.timestamp,
            "observed_channel_count": len(item.raw_values),
            "quality_status_bitmask": item.flags,
            "rail_channel_mask": item.rail_mask,
            "previous_rail_channel_mask": previous_rail_mask,
            "discontinuity_id": item.discontinuity_id,
            "recorded_at": _now(),
        }
        # Final Phase 7A1 rule: values are duplicated here only when malformed
        # data were excluded from the scientific recording.
        if malformed:
            result["observed_values"] = [repr(value) for value in item.raw_values]
        return result

    def _fail(self, code: str, **details) -> None:
        first = False
        with self._state_lock:
            if self._failure is None:
                self._failure = {"code": str(code), "recorded_at": _now(), **details}
                first = True
        if first and self._failure_callback is not None:
            # (OBCI_58 defect A) this used to end in ``except Exception:
            # pass``, which silently discarded the integrity-failure stop when
            # the callback could not schedule it (``open`` ran on the
            # start worker thread, so no loop was captured here). The callback
            # is now responsible for reaching the application loop from any
            # thread; if it still raises, that is logged at ERROR and kept on
            # the failure record (it ends up in the integrity summary), never
            # swallowed. It is not re-raised: _fail runs on the writer or the
            # stream thread, and raising there would also lose the summary.
            try:
                if self._event_loop is not None and self._event_loop.is_running():
                    self._event_loop.call_soon_threadsafe(self._failure_callback, str(code))
                else:
                    self._failure_callback(str(code))
            except Exception as exc:
                logger.error(
                    "Recording integrity failure %r: the failure callback (Run stop) "
                    "could not be invoked: %s: %s",
                    str(code),
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                with self._state_lock:
                    if self._failure is not None:
                        self._failure["failure_callback_error"] = {
                            "error_type": type(exc).__name__,
                            "message": str(exc),
                        }


def _build_physical_sd_integrity_artifacts(source: Path, destination: Path) -> dict:
    """Index stock physical rows exclusively through the production decoder."""

    destination.mkdir(parents=True, exist_ok=True)
    index_path = destination / "sd_row_index.v1.csv"
    anomaly_path = destination / "sd_anomalies.v1.jsonl"
    summary_path = destination / "sd_summary.v1.json"
    inspection = inspect_openbci_cyton_daisy_sd(source)
    rows = inspection.rows
    discontinuity_id = 0
    railed_row_count = 0
    rail_transition_count = 0
    previous_rail_mask = 0
    rail_masks_seen: set[int] = set()
    anomalies: list[dict] = []
    with index_path.open("w", newline="", encoding="utf-8") as index_handle:
        writer = csv.DictWriter(index_handle, fieldnames=INDEX_FIELDS)
        writer.writeheader()
        for persisted_index, row in enumerate(rows):
            flags = RecordingQualityFlag.VALID
            gap_id = None
            if row.continuous_from_previous is False:
                flags |= RecordingQualityFlag.PACKET_GAP
                discontinuity_id += 1
                gap_id = discontinuity_id
            rail_mask = rail_channel_mask(row.channel_values_uv)
            if rail_mask:
                flags |= RecordingQualityFlag.RAILED
                railed_row_count += 1
                rail_masks_seen.add(rail_mask)
            if rail_mask != previous_rail_mask:
                rail_transition_count += 1
            previous_rail_mask = rail_mask
            identity = (
                f"physical-line:{row.source_line_number}:"
                f"counter:{row.board_sample_counter:02X}"
            )
            anomaly_id = ""
            if gap_id is not None:
                anomaly_id = f"sd-discontinuity-{gap_id}"
                anomalies.append({
                    "schema_version": "recording_integrity_anomaly.v1",
                    "anomaly_record_id": anomaly_id,
                    "anomaly_types": ["packet_gap"],
                    "source": "sd",
                    "source_kind": "physical_openbci_cyton_daisy",
                    "source_row_index": row.source_line_number - 1,
                    "source_line_number": row.source_line_number,
                    "source_sample_identity": identity,
                    "quality_status_bitmask": int(flags),
                    "rail_channel_mask": rail_mask,
                    "discontinuity_id": gap_id,
                    "recorded_at": _now(),
                })
            writer.writerow({
                "source_row_index": row.source_line_number - 1,
                "source_line_number": row.source_line_number,
                "persisted_row_index": persisted_index,
                "source_sample_identity": identity,
                "packet_counter": row.board_sample_counter,
                "source_timestamp": "",
                "observed_channel_count": NUM_EEG_CHANNELS,
                "quality_status_bitmask": int(flags),
                "rail_channel_mask": rail_mask,
                "discontinuity_id": "" if gap_id is None else gap_id,
                "anomaly_record_id": anomaly_id,
                "aux_word_count": len(row.raw_aux_words),
                "marker_byte": "" if row.marker_byte is None else row.marker_byte,
                "terminal_partial": 0,
            })
        terminal = inspection.terminal_partial
        if terminal is not None:
            anomaly_id = "sd-terminal-partial"
            flags = RecordingQualityFlag.SHORT_CHANNEL_ROW | RecordingQualityFlag.PARSE_FAILURE
            writer.writerow({
                "source_row_index": terminal.source_line_number - 1,
                "source_line_number": terminal.source_line_number,
                "persisted_row_index": "",
                "source_sample_identity": terminal.source_sample_identity,
                "packet_counter": "",
                "source_timestamp": "",
                "observed_channel_count": max(0, terminal.observed_column_count - 1),
                "quality_status_bitmask": int(flags),
                "rail_channel_mask": 0,
                "discontinuity_id": "",
                "anomaly_record_id": anomaly_id,
                "aux_word_count": "",
                "marker_byte": "",
                "terminal_partial": 1,
            })
            anomalies.append({
                "schema_version": "recording_integrity_anomaly.v1",
                "anomaly_record_id": anomaly_id,
                "anomaly_types": ["terminal_close_partial_row"],
                "source": "sd",
                "source_kind": "physical_openbci_cyton_daisy",
                "source_row_index": terminal.source_line_number - 1,
                "source_line_number": terminal.source_line_number,
                "source_sample_identity": terminal.source_sample_identity,
                "quality_status_bitmask": int(flags),
                "discontinuity_id": None,
                "scientific_row_excluded": True,
                "recorded_at": _now(),
            })
    cut_stamp = inspection.terminal_partial_stamp
    if cut_stamp is not None:
        # A stamp cut by the v3.1.2 close is not a sample row (no row-index
        # line) and never a board time; it is recorded as truncation evidence.
        anomalies.append({
            "schema_version": "recording_integrity_anomaly.v1",
            "anomaly_record_id": "sd-terminal-partial-stamp",
            "anomaly_types": ["terminal_close_partial_stamp"],
            "source": "sd",
            "source_kind": "physical_openbci_cyton_daisy",
            "source_row_index": cut_stamp.source_line_number - 1,
            "source_line_number": cut_stamp.source_line_number,
            "source_sample_identity": cut_stamp.source_sample_identity,
            "label": cut_stamp.label,
            "observed_label_text": cut_stamp.observed_label_text,
            "observed_value_prefix": cut_stamp.observed_value_prefix,
            "trimmed_byte_count": cut_stamp.trimmed_byte_count,
            "trimmed_text": cut_stamp.trimmed_text,
            "board_time_recorded": False,
            "recorded_at": _now(),
        })
    with anomaly_path.open("w", encoding="utf-8") as anomaly_handle:
        for anomaly in anomalies:
            anomaly_handle.write(json.dumps(anomaly, separators=(",", ":")) + "\n")
    terminal_count = int(inspection.terminal_partial is not None)
    summary = {
        "schema_version": "recording_integrity_summary.v1",
        "row_index_schema": RECORDING_ROW_INDEX_SCHEMA,
        "source": "sd",
        "source_kind": "physical_openbci_cyton_daisy",
        "source_row_count": len(rows) + terminal_count,
        "complete_physical_row_count": len(rows),
        "persisted_scientific_row_count": len(rows),
        "physical_sample_rate_hz": 250.0,
        "rows_without_aux_count": sum(not row.raw_aux_words for row in rows),
        "rows_with_aux_count": sum(bool(row.raw_aux_words) for row in rows),
        "terminal_partial_row_count": terminal_count,
        "terminal_partial_stamp_count": int(cut_stamp is not None),
        "terminal_partial_stamp_trimmed_byte_count": cut_stamp.trimmed_byte_count if cut_stamp else 0,
        "terminal_partial_stamp_trimmed_text": cut_stamp.trimmed_text if cut_stamp else "",
        "malformed_row_count": 0,
        "nonfinite_row_count": 0,
        "anomaly_count": len(anomalies),
        "railed_row_count": railed_row_count,
        "rail_transition_count": rail_transition_count,
        "discontinuity_count": discontinuity_id,
        "status": "complete_with_terminal_partial" if terminal_count else "complete",
        "failure": None,
        "identity_range": {
            "first": f"physical-line:{rows[0].source_line_number}:counter:{rows[0].board_sample_counter:02X}",
            "last": f"physical-line:{rows[-1].source_line_number}:counter:{rows[-1].board_sample_counter:02X}",
        },
        "timestamp_range": {"first": None, "last": None, "minimum": None, "maximum": None},
        "packet_counter_range": {
            "first": rows[0].board_sample_counter,
            "last": rows[-1].board_sample_counter,
        },
        "gap_summary": {"count": discontinuity_id},
        "rail_summary": {
            "railed_row_count": railed_row_count,
            "transition_count": rail_transition_count,
            "observed_channel_masks": sorted(rail_masks_seen),
        },
        "artifact_digests": {
            "source_sd": {"path": source.name, "digest": file_sha256(source)},
            "row_index": {"path": index_path.name, "digest": file_sha256(index_path)},
            "anomalies": {"path": anomaly_path.name, "digest": file_sha256(anomaly_path)},
        },
        "completed_at": _now(),
    }
    atomic_write_json(summary_path, summary)
    return summary


def build_sd_integrity_artifacts(
    source_file: str | Path,
    output_dir: str | Path,
    *,
    source_kind: str = "emulator_provisional",
) -> dict:
    """Index an attached SD text/CSV without silently skipping malformed rows."""

    source = filesystem_path(Path(source_file).absolute())
    destination = filesystem_path(Path(output_dir).absolute())
    if source_kind == "physical_openbci_cyton_daisy":
        return _build_physical_sd_integrity_artifacts(source, destination)
    if source_kind != "emulator_provisional":
        raise ValueError(f"Unsupported authoritative SD source kind: {source_kind}")
    destination.mkdir(parents=True, exist_ok=True)
    index_path = destination / "sd_row_index.v1.csv"
    anomaly_path = destination / "sd_anomalies.v1.jsonl"
    summary_path = destination / "sd_summary.v1.json"
    counts = {
        "source_row_count": 0,
        "persisted_scientific_row_count": 0,
        "malformed_row_count": 0,
        "nonfinite_row_count": 0,
        "anomaly_count": 0,
        "railed_row_count": 0,
        "rail_transition_count": 0,
        "discontinuity_count": 0,
    }
    previous_rail_mask = 0
    previous_packet = None
    previous_timestamp = None
    discontinuity_id = 0
    first_identity = None
    last_identity = None
    first_timestamp = None
    last_timestamp = None
    timestamp_min = None
    timestamp_max = None
    first_packet = None
    gap_summaries = []
    rail_masks_seen = set()
    seen_unusual_rail_masks = set()
    data_lines = []
    with source.open("r", encoding="utf-8", errors="replace") as handle:
        for physical_line, line in enumerate(handle):
            if line.startswith("%") or not line.strip():
                continue
            data_lines.append((physical_line, line))
    if not data_lines:
        atomic_write_json(summary_path, {
            "schema_version": "recording_integrity_summary.v1",
            "source": "sd",
            **counts,
            "status": "failed",
            "failure": {"code": "no_data_rows"},
            "artifact_digests": {},
        })
        return json.loads(summary_path.read_text(encoding="utf-8"))

    header = next(csv.reader([data_lines[0][1]]), [])
    normalized = [str(value).strip().lower() for value in header]
    all_channel_indices = [
        index for index, name in enumerate(normalized)
        if re.fullmatch(r"(?:ch|channel)_?\d+", name)
    ]
    channel_indices = all_channel_indices[:NUM_EEG_CHANNELS]
    packet_index = next((i for i, name in enumerate(normalized) if name in {"package_counter", "packet_counter"}), None)
    sample_index = next((i for i, name in enumerate(normalized) if name in {"sample_index", "sample", "row_index"}), None)
    timestamp_index = next((i for i, name in enumerate(normalized) if name in {"timestamp", "timestamp_s", "time_s"}), None)
    placeholder_index = next((i for i, name in enumerate(normalized) if name in {
        "placeholder", "compatibility_placeholder", "placeholder_compatibility"
    }), None)

    with (
        index_path.open("w", newline="", encoding="utf-8") as index_handle,
        anomaly_path.open("w", encoding="utf-8") as anomaly_handle,
    ):
        writer = csv.DictWriter(index_handle, fieldnames=INDEX_FIELDS)
        writer.writeheader()
        for source_index, (physical_line, text) in enumerate(data_lines[1:]):
            row = next(csv.reader([text]), [])
            counts["source_row_count"] += 1
            flags = RecordingQualityFlag(0)
            values = [row[index] for index in channel_indices if index < len(row)]
            numeric = None
            if len(all_channel_indices) != NUM_EEG_CHANNELS:
                flags |= RecordingQualityFlag.MAPPING_CONFLICT
            if len(values) < NUM_EEG_CHANNELS:
                flags |= RecordingQualityFlag.SHORT_CHANNEL_ROW
            else:
                try:
                    numeric = [float(value) for value in values]
                except ValueError:
                    flags |= RecordingQualityFlag.NONNUMERIC
                if numeric is not None and any(not math.isfinite(value) for value in numeric):
                    flags |= RecordingQualityFlag.NONFINITE
                    counts["nonfinite_row_count"] += 1
                    numeric = None
            placeholder = False
            if placeholder_index is not None and placeholder_index < len(row):
                placeholder = str(row[placeholder_index]).strip().lower() in {"1", "true", "yes", "placeholder"}
            if placeholder:
                flags |= RecordingQualityFlag.PLACEHOLDER_COMPATIBILITY
                numeric = None
            if flags & RecordingQualityFlag.MAPPING_CONFLICT:
                numeric = None
            rail_mask = 0
            if numeric is not None:
                rail_mask = rail_channel_mask(numeric)
                if rail_mask:
                    flags |= RecordingQualityFlag.RAILED
                    counts["railed_row_count"] += 1

            packet = None
            if packet_index is not None and packet_index < len(row):
                try:
                    packet = int(row[packet_index])
                except ValueError:
                    flags |= RecordingQualityFlag.PARSE_FAILURE
            gap_id = None
            if packet is not None and previous_packet is not None and packet != (previous_packet + 1) % 256:
                flags |= RecordingQualityFlag.PACKET_GAP
                discontinuity_id += 1
                counts["discontinuity_count"] += 1
                gap_id = discontinuity_id
                gap_summaries.append({
                    "discontinuity_id": gap_id,
                    "expected_packet_counter": (previous_packet + 1) % 256,
                    "observed_packet_counter": packet,
                })
            if packet is not None:
                if first_packet is None:
                    first_packet = packet
                previous_packet = packet
            source_identity = row[sample_index] if sample_index is not None and sample_index < len(row) else f"physical-line:{physical_line}"
            timestamp = row[timestamp_index] if timestamp_index is not None and timestamp_index < len(row) else ""
            if first_identity is None:
                first_identity = source_identity
            last_identity = source_identity
            parsed_timestamp = None
            if timestamp != "":
                try:
                    parsed_timestamp = float(timestamp)
                    if not math.isfinite(parsed_timestamp):
                        raise ValueError("nonfinite timestamp")
                except ValueError:
                    flags |= RecordingQualityFlag.PARSE_FAILURE
            if parsed_timestamp is not None:
                if first_timestamp is None:
                    first_timestamp = parsed_timestamp
                if previous_timestamp is not None:
                    if parsed_timestamp == previous_timestamp:
                        flags |= RecordingQualityFlag.DUPLICATE_TIMESTAMP
                    elif parsed_timestamp < previous_timestamp:
                        flags |= RecordingQualityFlag.DECREASING_TIMESTAMP
                previous_timestamp = parsed_timestamp
                last_timestamp = parsed_timestamp
                timestamp_min = parsed_timestamp if timestamp_min is None else min(timestamp_min, parsed_timestamp)
                timestamp_max = parsed_timestamp if timestamp_max is None else max(timestamp_max, parsed_timestamp)
            if flags & RecordingQualityFlag.PARSE_FAILURE:
                numeric = None
            persisted_index = None
            if numeric is not None:
                flags |= RecordingQualityFlag.VALID
                persisted_index = counts["persisted_scientific_row_count"]
                counts["persisted_scientific_row_count"] += 1
            else:
                counts["malformed_row_count"] += 1
            anomaly_types = []
            if flags & RecordingQualityFlag.SHORT_CHANNEL_ROW:
                anomaly_types.append("short_channel_row")
            if flags & RecordingQualityFlag.NONNUMERIC:
                anomaly_types.append("nonnumeric_values")
            if flags & RecordingQualityFlag.NONFINITE:
                anomaly_types.append("nonfinite_values")
            if flags & RecordingQualityFlag.PARSE_FAILURE:
                anomaly_types.append("parse_failure")
            if flags & RecordingQualityFlag.PACKET_GAP:
                anomaly_types.append("packet_gap")
            if flags & RecordingQualityFlag.DUPLICATE_TIMESTAMP:
                anomaly_types.append("duplicate_timestamp")
            if flags & RecordingQualityFlag.DECREASING_TIMESTAMP:
                anomaly_types.append("decreasing_timestamp")
            if flags & RecordingQualityFlag.PLACEHOLDER_COMPATIBILITY:
                anomaly_types.append("placeholder_compatibility_row")
            if flags & RecordingQualityFlag.MAPPING_CONFLICT:
                anomaly_types.append("mapping_conflict")
            prior_rail_mask = previous_rail_mask
            if rail_mask != prior_rail_mask:
                counts["rail_transition_count"] += 1
                anomaly_types.append(
                    "rail_episode_started" if prior_rail_mask == 0 else
                    "rail_episode_ended" if rail_mask == 0 else "rail_mask_changed"
                )
            previous_rail_mask = rail_mask
            if rail_mask:
                rail_masks_seen.add(rail_mask)
            if rail_mask and rail_mask.bit_count() > 1 and rail_mask not in seen_unusual_rail_masks:
                anomaly_types.append("unusual_rail_mask")
                seen_unusual_rail_masks.add(rail_mask)
            anomaly_id = f"sd-anomaly-{uuid.uuid4().hex}" if anomaly_types else ""
            writer.writerow({
                "source_row_index": source_index,
                "persisted_row_index": "" if persisted_index is None else persisted_index,
                "source_sample_identity": source_identity,
                "packet_counter": "" if packet is None else packet,
                "source_timestamp": timestamp,
                "observed_channel_count": len(values),
                "quality_status_bitmask": int(flags),
                "rail_channel_mask": rail_mask,
                "discontinuity_id": "" if gap_id is None else gap_id,
                "anomaly_record_id": anomaly_id,
            })
            if anomaly_types:
                anomaly = {
                    "schema_version": "recording_integrity_anomaly.v1",
                    "anomaly_record_id": anomaly_id,
                    "anomaly_types": anomaly_types,
                    "source": "sd",
                    "source_row_index": source_index,
                    "source_sample_identity": source_identity,
                    "quality_status_bitmask": int(flags),
                    "rail_channel_mask": rail_mask,
                    "previous_rail_channel_mask": prior_rail_mask,
                    "discontinuity_id": gap_id,
                    "recorded_at": _now(),
                }
                if numeric is None:
                    anomaly["observed_values"] = [repr(value) for value in row]
                anomaly_handle.write(json.dumps(anomaly, separators=(",", ":")) + "\n")
                counts["anomaly_count"] += 1
    summary = {
        "schema_version": "recording_integrity_summary.v1",
        "row_index_schema": RECORDING_ROW_INDEX_SCHEMA,
        "source": "sd",
        **counts,
        "status": "complete" if counts["malformed_row_count"] == 0 else "complete_with_anomalies",
        "failure": None,
        "identity_range": {"first": first_identity, "last": last_identity},
        "timestamp_range": {
            "first": first_timestamp,
            "last": last_timestamp,
            "minimum": timestamp_min,
            "maximum": timestamp_max,
        },
        "packet_counter_range": {"first": first_packet, "last": previous_packet},
        "gap_summary": {"count": discontinuity_id, "discontinuities": gap_summaries},
        "rail_summary": {
            "railed_row_count": counts["railed_row_count"],
            "transition_count": counts["rail_transition_count"],
            "observed_channel_masks": sorted(rail_masks_seen),
        },
        "artifact_digests": {
            "source_sd": {"path": source.name, "digest": file_sha256(source)},
            "row_index": {"path": index_path.name, "digest": file_sha256(index_path)},
            "anomalies": {"path": anomaly_path.name, "digest": file_sha256(anomaly_path)},
        },
        "completed_at": _now(),
    }
    atomic_write_json(summary_path, summary)
    return summary
