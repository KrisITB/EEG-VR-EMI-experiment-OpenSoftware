"""QC-only Cyton+Daisy BrainFlow wireless-marker diagnostic.

This module prepares one bounded technical validation path.  It never uses
BrainFlow's host-only marker channel and never opens or closes Cyton SD logging.
Real hardware execution is exposed only through the separately gated CLI.
"""

from __future__ import annotations

import math
import platform
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from eeg.acquisition.semantic_markers import (
    cyton_daisy_aux_words_from_bytes,
    cyton_daisy_marker_observations,
)
from eeg.board import BrainFlowManager, BoardShim
from emulators.semantic_marker_codec import SAFE_MARKER_ALPHABET
from emulators.semantic_transmission import DEFAULT_SEMANTIC_TRANSMISSION_TIMING


REPORT_SCHEMA_VERSION = "cyton_brainflow_wireless_marker_diagnostic.v2"
CLASSIFICATION = "TECHNICAL_VALIDATION"
MARKER_COMMAND_PREFIX = "`"
PROBE_MARKER_BYTES = tuple(sorted(int(value) for value in SAFE_MARKER_ALPHABET)[:3])
DEFAULT_COLLECTION_DURATION_S = 1.0
STREAM_BUFFER_SIZE = 45000
DAISY_PAIR_GUARD_SAMPLES = 2
TRANSPORT_GUARD_DURATION_S = 0.25
MAX_RETURNED_EVIDENCE_SAMPLES = 1024
_REPRESENTATION_TOLERANCE = 1e-6


class _ProbeFailure(RuntimeError):
    """A bounded, neutral diagnostic failure with an explicit classification."""

    def __init__(self, classification: str, reason: str) -> None:
        super().__init__(reason)
        self.classification = classification
        self.reason = reason


if len(PROBE_MARKER_BYTES) < 3 or len(set(PROBE_MARKER_BYTES)) != len(PROBE_MARKER_BYTES):
    raise RuntimeError("SAFE_MARKER_ALPHABET cannot provide three distinct probe bytes")
if any(value == 0 or value not in set(SAFE_MARKER_ALPHABET) for value in PROBE_MARKER_BYTES):
    raise RuntimeError("Wireless-marker probe sequence is not Cyton-safe")


def evaluate_marker_sequence(
    expected: tuple[int, ...] | list[int],
    observed: tuple[int, ...] | list[int],
) -> dict[str, Any]:
    """Compare marker sequences exactly, including order and cardinality."""

    expected_values = [int(value) for value in expected]
    observed_values = [int(value) for value in observed]
    exact = observed_values == expected_values
    if exact:
        reason = None
    elif len(observed_values) < len(expected_values):
        reason = "missing marker observations"
    elif len(observed_values) > len(expected_values):
        reason = "extra marker observations"
    else:
        reason = "marker observations differ in value or order"
    return {
        "status": "passed" if exact else "failed_closed",
        "exact_match": exact,
        "expected": expected_values,
        "observed": observed_values,
        "failure_reason": reason,
    }


def _base_report(manager: Any) -> dict[str, Any]:
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "classification": CLASSIFICATION,
        "qc_only": True,
        "scientific_output_generated": False,
        "main_experiment_eligible": False,
        "production_slot_consumed": False,
        "execution_id": str(uuid.uuid4()),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "execution_identity": {
            "connection_identity": getattr(manager, "connection_identity", None),
            "connection_generation": getattr(manager, "connection_generation", None),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
        },
        "serial_port_label": getattr(manager, "serial_port", None),
        "expected_marker_bytes": list(PROBE_MARKER_BYTES),
        "marker_commands": [],
        "channel_metadata": None,
        "stream_timing": None,
        "row_progress": None,
        "returned_window_evidence": None,
        "raw_aux_observation_rows": [],
        "decoded_observations": [],
        "observed_marker_bytes": [],
        "marker_sequence_exact_match": False,
        "exact_match": False,
        "status": "failed",
        "failure_reason": None,
        "failure_classification": "probe_not_completed",
        "lifecycle": {
            "events": [],
            "collection_bounded": False,
            "sd_commands_permitted": False,
            "default_mode_restored": False,
            "release_confirmed": False,
            "cleanup_failures": [],
        },
    }


def _discover_channel_metadata(board: Any, board_api: Any) -> dict[str, Any]:
    """Discover Cyton+Daisy row metadata without requesting marker-channel data."""

    board_id = int(board.get_board_id())
    other_channels = [int(value) for value in board_api.get_other_channels(board_id)]
    if len(other_channels) < 7:
        raise RuntimeError("BrainFlow did not expose the seven Cyton+Daisy other channels")
    package_channel = int(board_api.get_package_num_channel(board_id))
    timestamp_channel = int(board_api.get_timestamp_channel(board_id))
    sampling_rate = int(board_api.get_sampling_rate(board_id))
    if sampling_rate <= 0:
        raise RuntimeError("BrainFlow returned an invalid Cyton+Daisy sampling rate")
    return {
        "board_id": board_id,
        "other_channels": other_channels,
        "raw_aux_marker_word": "AUX1",
        "raw_aux_marker_byte_relative_indices": [1, 2],
        "raw_aux_marker_channels": other_channels[1:3],
        "raw_aux_word_byte_order": "big-endian",
        "raw_aux_word_signed": True,
        "package_channel": package_channel,
        "timestamp_channel": timestamp_channel,
        "sampling_rate_hz": sampling_rate,
    }


def _brainflow_identity(board_api: Any) -> dict[str, Any]:
    version_getter = getattr(board_api, "get_version", None)
    try:
        version = str(version_getter()) if callable(version_getter) else None
    except Exception as exc:  # identity failure is evidence, not a reason to touch more state
        return {"version": None, "version_error": f"{type(exc).__name__}: {exc}"}
    return {"version": version, "version_error": None}


def _rounded_integer(value: float) -> int | None:
    if not math.isfinite(value):
        return None
    return int(round(value))


def _board_data_count(board: Any) -> int:
    """Return a non-negative integral board count without coercing bad evidence."""

    raw_count = board.get_board_data_count()
    if isinstance(raw_count, bool):
        raise RuntimeError("BrainFlow returned a non-integral board-data count")
    try:
        numeric_count = float(raw_count)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("BrainFlow returned an invalid board-data count") from exc
    if not math.isfinite(numeric_count) or not numeric_count.is_integer():
        raise RuntimeError("BrainFlow returned a non-integral board-data count")
    count = int(numeric_count)
    if count < 0:
        raise RuntimeError("BrainFlow returned a negative board-data count")
    return count


def _raw_aux_representation(
    raw_values: list[float],
) -> tuple[list[int | None], list[str]]:
    compensated_bytes: list[int | None] = []
    reasons: list[str] = []
    for relative_index, raw_value in enumerate(raw_values, start=1):
        compensated = raw_value * 2.0
        rounded = _rounded_integer(compensated)
        compensated_bytes.append(rounded)
        if rounded is None:
            reasons.append(f"other[{relative_index}]_nonfinite")
        elif abs(compensated - rounded) > _REPRESENTATION_TOLERANCE:
            reasons.append(f"other[{relative_index}]_not_half_byte_representable")
        elif not 0 <= rounded <= 255:
            reasons.append(f"other[{relative_index}]_outside_unsigned_byte_range")
    return compensated_bytes, reasons


def _decode_buffer(
    data: Any,
    metadata: dict[str, Any],
    *,
    requested_max_samples: int,
    required_samples_before_bound: int,
    available_samples_before_read: int,
    available_samples_after_read: int,
    relevant_interval_start_count: int,
    relevant_interval_target_count: int,
    relevant_interval_target_achieved: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not hasattr(data, "shape") or len(data.shape) != 2:
        raise RuntimeError("BrainFlow returned a non-matrix board buffer")
    row_count, column_count = (int(data.shape[0]), int(data.shape[1]))
    required_rows = [
        *metadata["other_channels"],
        metadata["package_channel"],
        metadata["timestamp_channel"],
    ]
    if not required_rows or max(required_rows) >= row_count or min(required_rows) < 0:
        raise RuntimeError("BrainFlow channel metadata is outside the returned buffer")
    if column_count > MAX_RETURNED_EVIDENCE_SAMPLES:
        raise RuntimeError("BrainFlow returned more columns than the bounded evidence limit")

    timestamps = tuple(
        float(data[metadata["timestamp_channel"], column])
        for column in range(column_count)
    )
    canonical_decode_error = None
    try:
        observations = cyton_daisy_marker_observations(
            data,
            timestamps,
            other_channels=metadata["other_channels"],
            package_channel=metadata["package_channel"],
            first_wireless_packet_index=0,
            first_command_ordinal=0,
        )
    except Exception as exc:
        observations = ()
        canonical_decode_error = f"{type(exc).__name__}: {exc}"
    decoded = [
        {
            "marker_byte": int(item.marker_byte),
            "command_ordinal": int(item.command_ordinal),
            "buffer_column": int(item.wireless_packet_index),
            "wireless_packet_index": int(item.wireless_packet_index),
            "wireless_packet_counter": int(item.wireless_packet_counter),
            "packet_timestamp_s": float(item.packet_production_timestamp_s),
            "source": "brainflow_cyton_daisy_raw_aux",
        }
        for item in observations
    ]
    accepted_by_column: dict[int, dict[str, Any]] = {}
    for item in decoded:
        column = int(item["buffer_column"])
        if column < 0 or column >= column_count or column in accepted_by_column:
            raise RuntimeError(
                "Canonical raw-AUX observation mapping is outside the bounded buffer"
            )
        accepted_by_column[column] = item

    permitted_markers = set(int(value) for value in SAFE_MARKER_ALPHABET)
    columns: list[dict[str, Any]] = []
    representation_mismatch_columns: list[int] = []
    decoder_rejected_marker_columns: list[int] = []
    package_representation_mismatch_columns: list[int] = []
    package_counters: list[int | None] = []
    for column in range(column_count):
        package_raw = float(data[metadata["package_channel"], column])
        package_rounded = _rounded_integer(package_raw)
        package_counter = package_rounded & 0xFF if package_rounded is not None else None
        package_valid = (
            package_rounded is not None
            and abs(package_raw - package_rounded) <= _REPRESENTATION_TOLERANCE
            and 0 <= package_rounded <= 255
            and package_counter % 2 == 0
        )
        if not package_valid:
            package_representation_mismatch_columns.append(column)
        package_counters.append(package_counter)

        footer_raw = float(data[metadata["other_channels"][0], column])
        footer_rounded = _rounded_integer(footer_raw)
        raw_aux = [
            float(data[channel, column])
            for channel in metadata["other_channels"][1:7]
        ]
        compensated_bytes, representation_reasons = _raw_aux_representation(raw_aux)
        if representation_reasons:
            representation_mismatch_columns.append(column)
        aux_words = (
            None
            if representation_reasons
            else list(cyton_daisy_aux_words_from_bytes(compensated_bytes))
        )

        accepted = accepted_by_column.get(column)
        marker_candidate = aux_words[0] if aux_words is not None else None
        unused_words = aux_words[1:] if aux_words is not None else []
        if accepted is not None:
            disposition = "accepted_marker"
            rejection_reason = None
            decoded_marker = int(accepted["marker_byte"])
        elif representation_reasons:
            disposition = "runtime_aux_representation_mismatch"
            rejection_reason = ";".join(representation_reasons)
            decoded_marker = None
        elif marker_candidate in permitted_markers and any(unused_words):
            disposition = "rejected_marker_candidate"
            rejection_reason = "nonzero_unused_raw_aux_words"
            decoded_marker = None
            decoder_rejected_marker_columns.append(column)
        elif marker_candidate in permitted_markers:
            disposition = "canonical_decoder_rejection"
            rejection_reason = "canonical_decoder_did_not_accept_valid_local_candidate"
            decoded_marker = None
            decoder_rejected_marker_columns.append(column)
        else:
            disposition = "no_marker_candidate"
            rejection_reason = "aux1_word_not_in_safe_marker_alphabet"
            decoded_marker = None

        columns.append({
            "buffer_column": column,
            "package_number_raw": package_raw,
            "package_counter": package_counter,
            "package_counter_representation_valid": package_valid,
            "footer_metadata_raw": footer_raw,
            "footer_metadata_rounded": footer_rounded,
            "timestamp_s": timestamps[column],
            "raw_other_channels_1_through_6": raw_aux,
            "daisy_compensated_raw_aux_bytes": compensated_bytes,
            "daisy_compensated_aux_words": aux_words,
            "raw_aux_representation_status": (
                "mismatch" if representation_reasons else "expected_half_byte_values"
            ),
            "raw_aux_representation_reasons": representation_reasons,
            "decode_disposition": disposition,
            "decode_rejection_reason": rejection_reason,
            "decoded_marker_byte": decoded_marker,
        })

    package_discontinuities = []
    for column in range(1, column_count):
        previous = package_counters[column - 1]
        current = package_counters[column]
        if previous is None or current is None or current != (previous + 2) % 256:
            package_discontinuities.append({
                "previous_buffer_column": column - 1,
                "buffer_column": column,
                "previous_package_counter": previous,
                "package_counter": current,
                "delta_mod_256": (
                    None if previous is None or current is None else (current - previous) % 256
                ),
                "expected_delta_mod_256": 2,
            })

    timestamp_discontinuities = []
    for column in range(1, column_count):
        previous = timestamps[column - 1]
        current = timestamps[column]
        if not math.isfinite(previous) or not math.isfinite(current) or current <= previous:
            timestamp_discontinuities.append({
                "previous_buffer_column": column - 1,
                "buffer_column": column,
                "previous_timestamp_s": previous,
                "timestamp_s": current,
            })

    accepted_rows = [columns[int(item["buffer_column"])] for item in decoded]
    returned_start_lower_bound = max(
        0,
        int(available_samples_before_read) - column_count,
    )
    returned_start_upper_bound = max(
        0,
        int(available_samples_after_read) - column_count,
    )
    relevant_interval_clipped = (
        returned_start_upper_bound > int(relevant_interval_start_count)
    )
    evidence = {
        "requested_max_samples": int(requested_max_samples),
        "required_samples_before_evidence_bound": int(required_samples_before_bound),
        "evidence_sample_limit": MAX_RETURNED_EVIDENCE_SAMPLES,
        "request_limited_by_evidence_bound": (
            max(
                int(required_samples_before_bound),
                int(available_samples_before_read),
            ) > int(requested_max_samples)
        ),
        "available_samples_before_read": int(available_samples_before_read),
        "available_samples_after_read": int(available_samples_after_read),
        "estimated_latest_n_start_offset": returned_start_lower_bound,
        "latest_n_start_offset_upper_bound": returned_start_upper_bound,
        "relevant_interval_start_count": int(relevant_interval_start_count),
        "relevant_interval_target_count": int(relevant_interval_target_count),
        "relevant_interval_clipped": relevant_interval_clipped,
        "evidence_bound_status": (
            "relevant_interval_clipped"
            if relevant_interval_clipped
            else (
                "complete_relevant_interval_retained"
                if relevant_interval_target_achieved
                else "post_marker_target_not_achieved"
            )
        ),
        "tail_truncated_before_read": relevant_interval_clipped,
        "returned_shape": [row_count, column_count],
        "returned_row_count": row_count,
        "returned_column_count": column_count,
        "returned_more_than_requested": column_count > int(requested_max_samples),
        "first_package_counter": package_counters[0] if package_counters else None,
        "last_package_counter": package_counters[-1] if package_counters else None,
        "first_footer_metadata_raw": columns[0]["footer_metadata_raw"] if columns else None,
        "last_footer_metadata_raw": columns[-1]["footer_metadata_raw"] if columns else None,
        "first_timestamp_s": timestamps[0] if timestamps else None,
        "last_timestamp_s": timestamps[-1] if timestamps else None,
        "returned_timestamp_span_s": (
            timestamps[-1] - timestamps[0] if len(timestamps) >= 2 else 0.0
        ),
        "canonical_decode_status": (
            "completed" if canonical_decode_error is None else "failed_closed"
        ),
        "canonical_decode_error": canonical_decode_error,
        "runtime_aux_representation_mismatch_columns": representation_mismatch_columns,
        "package_counter_representation_mismatch_columns": (
            package_representation_mismatch_columns
        ),
        "decoder_rejected_marker_columns": decoder_rejected_marker_columns,
        "package_counter_discontinuities": package_discontinuities,
        "timestamp_discontinuities": timestamp_discontinuities,
        "accepted_marker_observation_count": len(decoded),
        "columns": columns,
    }
    return decoded, accepted_rows, evidence


def _failure_classification(
    comparison: dict[str, Any],
    window: dict[str, Any],
) -> tuple[str, str | None]:
    if window["tail_truncated_before_read"]:
        return (
            "capture_tail_truncation",
            "bounded latest-N read excluded samples that existed before the returned tail",
        )
    if window["runtime_aux_representation_mismatch_columns"]:
        return (
            "runtime_aux_representation_mismatch",
            "returned raw AUX values do not match the expected Daisy half-byte representation",
        )
    if window["canonical_decode_status"] != "completed":
        return "decoder_failure", str(window["canonical_decode_error"])
    if window["decoder_rejected_marker_columns"]:
        return (
            "decoder_rejection",
            "one or more safe marker candidates were rejected by strict raw-AUX decoding",
        )
    if (
        window["returned_more_than_requested"]
        or window["package_counter_representation_mismatch_columns"]
        or window["package_counter_discontinuities"]
        or window["timestamp_discontinuities"]
    ):
        return (
            "packet_discontinuity",
            "returned package counters or timestamps are not a continuous Cyton+Daisy window",
        )
    if comparison["exact_match"]:
        return "marker_sequence_observed", None
    return (
        "marker_observation_absent_after_adequate_row_horizon",
        "marker observation was absent after the bounded row-progress evidence horizon; "
        "transport path and root cause remain unresolved",
    )


async def run_wireless_marker_probe(
    manager: Any,
    *,
    board_api: Any = BoardShim,
    sleep_fn: Callable[[float], None] = time.sleep,
    wall_clock: Callable[[], float] = time.time,
    monotonic_clock: Callable[[], float] = time.monotonic,
    collection_duration_s: float = DEFAULT_COLLECTION_DURATION_S,
) -> dict[str, Any]:
    """Run one bounded no-SD raw-AUX probe on an already connected manager."""

    report = _base_report(manager)
    lifecycle = report["lifecycle"]
    board = getattr(manager, "board", None)
    marker_mode_established = False
    stopped_after_collection = False
    stream_state_proven_stopped = False
    primary_failure: Exception | None = None

    try:
        if getattr(manager, "source_mode", None) != "hardware" or board is None:
            raise RuntimeError("A real BrainFlow Cyton+Daisy session is required")
        if getattr(manager, "is_emulator", False):
            raise RuntimeError("The wireless-marker diagnostic cannot run against the emulator")
        if getattr(manager, "recovery_required", False):
            raise RuntimeError("Board configuration recovery is already required")
        duration = float(collection_duration_s)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("collection_duration_s must be finite and positive")

        report["brainflow_identity"] = _brainflow_identity(board_api)
        metadata = _discover_channel_metadata(board, board_api)
        report["channel_metadata"] = metadata

        manager._stop_physical_stream_for_lifecycle(
            "cyton_brainflow_wireless_marker_before_configuration"
        )
        if getattr(manager, "_physical_streaming", True):
            raise RuntimeError("Stopped state was not proven before marker-mode configuration")
        stream_state_proven_stopped = True
        lifecycle["events"].append("stopped_before_configuration")
        board.get_board_data()
        lifecycle["events"].append("pre_probe_buffer_drained")

        sampling_rate_hz = int(metadata["sampling_rate_hz"])
        poll_interval_max_s = 1.0 / sampling_rate_hz
        transport_guard_samples = int(math.ceil(
            sampling_rate_hz * TRANSPORT_GUARD_DURATION_S
        ))
        request_guard_rows = DAISY_PAIR_GUARD_SAMPLES + transport_guard_samples
        post_marker_horizon_rows = int(math.ceil(sampling_rate_hz * duration))
        post_marker_nominal_horizon_s = post_marker_horizon_rows / sampling_rate_hz
        post_marker_deadline_s = (
            post_marker_nominal_horizon_s + 2.0 * poll_interval_max_s
        )
        row_progress = {
            "post_drain_count": None,
            "readiness_status": "not_started",
            "readiness_poll_count": 0,
            "readiness_count": None,
            "readiness_timeout_s": TRANSPORT_GUARD_DURATION_S,
            "poll_interval_max_s": poll_interval_max_s,
            "first_marker_pre_count": None,
            "final_marker_complete_count": None,
            "post_marker_horizon_rows": post_marker_horizon_rows,
            "post_marker_target_count": None,
            "post_marker_achieved_count": None,
            "post_marker_progress_rows": None,
            "post_marker_horizon_status": "not_started",
            "post_marker_nominal_horizon_s": post_marker_nominal_horizon_s,
            "post_marker_deadline_s": post_marker_deadline_s,
            "post_marker_poll_count": 0,
            "available_samples_before_read": None,
            "available_samples_after_read": None,
            "request_guard_rows": request_guard_rows,
            "guarded_nominal_request": None,
            "requested_max_samples": None,
            "relevant_interval_clipped": None,
            "evidence_bound_status": "not_evaluated",
            "count_inconsistencies": [],
        }
        report["row_progress"] = row_progress

        def observed_count(stage: str) -> int:
            try:
                return _board_data_count(board)
            except Exception as exc:
                row_progress["count_inconsistencies"].append({
                    "stage": stage,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                raise

        try:
            post_drain_count = observed_count("post_drain_count")
        except Exception as exc:
            row_progress["readiness_status"] = "clean_baseline_not_established"
            raise _ProbeFailure(
                "stream_readiness_not_established",
                "a clean empty pre-start board-count baseline was not established; "
                "marker transmission was not attempted and root cause remains unresolved",
            ) from exc
        row_progress["post_drain_count"] = post_drain_count
        if post_drain_count != 0:
            row_progress["readiness_status"] = "clean_baseline_not_established"
            raise _ProbeFailure(
                "stream_readiness_not_established",
                "a clean empty pre-start board-count baseline was not established; "
                "marker transmission was not attempted and root cause remains unresolved",
            )
        lifecycle["events"].append("empty_pre_start_count_confirmed")

        marker_evidence = manager.establish_stopped_marker_mode(
            provenance="cyton_brainflow_wireless_marker_probe"
        )
        if not marker_evidence.get("marker_mode_verified"):
            raise RuntimeError("Cyton marker mode was not verified")
        marker_mode_established = True
        lifecycle["events"].append("marker_mode_verified")

        stream_state_proven_stopped = False
        stream_start_invocation_wall = float(wall_clock())
        stream_start_invocation_monotonic = float(monotonic_clock())
        board.start_stream(STREAM_BUFFER_SIZE)
        stream_start_return_wall = float(wall_clock())
        stream_start_return_monotonic = float(monotonic_clock())
        if (
            not math.isfinite(stream_start_invocation_monotonic)
            or not math.isfinite(stream_start_return_monotonic)
            or stream_start_return_monotonic < stream_start_invocation_monotonic
        ):
            raise RuntimeError("Monotonic clock was invalid across stream start")
        manager._physical_streaming = True
        report["stream_timing"] = {
            "start_invocation_wall_time_s": stream_start_invocation_wall,
            "start_invocation_monotonic_time_s": stream_start_invocation_monotonic,
            "start_return_wall_time_s": stream_start_return_wall,
            "start_return_monotonic_time_s": stream_start_return_monotonic,
            "start_call_duration_s": (
                stream_start_return_monotonic - stream_start_invocation_monotonic
            ),
            "pre_read_wall_time_s": None,
            "pre_read_monotonic_time_s": None,
            "post_read_wall_time_s": None,
            "post_read_monotonic_time_s": None,
            "read_call_duration_s": None,
        }
        lifecycle["events"].append("stream_started")

        readiness_deadline = (
            stream_start_return_monotonic + TRANSPORT_GUARD_DURATION_S
        )
        last_count = post_drain_count
        while True:
            readiness_poll_started = float(monotonic_clock())
            current_count = observed_count("readiness")
            row_progress["readiness_poll_count"] += 1
            if current_count < 0 or current_count < last_count:
                row_progress["count_inconsistencies"].append({
                    "stage": "readiness",
                    "previous_count": last_count,
                    "current_count": current_count,
                })
                raise RuntimeError(
                    "BrainFlow board-data count regressed during stream readiness"
                )
            last_count = current_count
            if current_count > post_drain_count:
                row_progress["readiness_status"] = "established"
                row_progress["readiness_count"] = current_count
                lifecycle["events"].append("first_live_row_readiness_established")
                break
            readiness_now = float(monotonic_clock())
            if (
                not math.isfinite(readiness_now)
                or readiness_now < stream_start_return_monotonic
            ):
                raise RuntimeError("Monotonic clock was invalid during stream readiness")
            if readiness_now >= readiness_deadline:
                row_progress["readiness_status"] = "deadline_reached_without_progress"
                row_progress["readiness_count"] = current_count
                raise _ProbeFailure(
                    "stream_readiness_not_established",
                    "no post-start board-row production was observed from the confirmed "
                    "empty buffer before the bounded readiness deadline; marker "
                    "transmission was not attempted and root cause remains unresolved",
                )
            next_poll_delay = min(
                readiness_deadline - readiness_now,
                max(0.0, readiness_poll_started + poll_interval_max_s - readiness_now),
            )
            sleep_fn(next_poll_delay)

        spacing = float(DEFAULT_SEMANTIC_TRANSMISSION_TIMING.inter_byte_interval_s)
        for ordinal, marker_byte in enumerate(PROBE_MARKER_BYTES):
            if ordinal == 0:
                first_marker_pre_count = observed_count("first_marker_pre_count")
                if first_marker_pre_count < last_count:
                    row_progress["count_inconsistencies"].append({
                        "stage": "first_marker_pre_count",
                        "previous_count": last_count,
                        "current_count": first_marker_pre_count,
                    })
                    raise RuntimeError(
                        "BrainFlow board-data count regressed before marker transmission"
                    )
                last_count = first_marker_pre_count
                row_progress["first_marker_pre_count"] = first_marker_pre_count
            sent_wall = float(wall_clock())
            sent_monotonic = float(monotonic_clock())
            response = manager.send_board_command(
                MARKER_COMMAND_PREFIX + chr(marker_byte),
                provenance="cyton_brainflow_wireless_marker_probe",
            )
            completed_wall = float(wall_clock())
            completed_monotonic = float(monotonic_clock())
            if (
                not math.isfinite(sent_monotonic)
                or not math.isfinite(completed_monotonic)
                or completed_monotonic < sent_monotonic
            ):
                raise RuntimeError("Monotonic clock was invalid across a marker command")
            report["marker_commands"].append({
                "ordinal": ordinal,
                "marker_byte": marker_byte,
                "host_send_wall_time_s": sent_wall,
                "host_send_monotonic_time_s": sent_monotonic,
                "host_send_completed_wall_time_s": completed_wall,
                "host_send_completed_monotonic_time_s": completed_monotonic,
                "host_send_duration_s": completed_monotonic - sent_monotonic,
                "response": str(response),
            })
            if ordinal + 1 < len(PROBE_MARKER_BYTES):
                sleep_fn(spacing)
        final_marker_completion_monotonic = completed_monotonic
        final_marker_complete_count = observed_count("final_marker_complete_count")
        if final_marker_complete_count < last_count:
            row_progress["count_inconsistencies"].append({
                "stage": "final_marker_complete_count",
                "previous_count": last_count,
                "current_count": final_marker_complete_count,
            })
            raise RuntimeError(
                "BrainFlow board-data count regressed across marker transmission"
            )
        last_count = final_marker_complete_count
        row_progress["final_marker_complete_count"] = final_marker_complete_count
        lifecycle["events"].append("markers_sent")

        post_marker_target_count = final_marker_complete_count + post_marker_horizon_rows
        row_progress["post_marker_target_count"] = post_marker_target_count
        row_progress["post_marker_horizon_status"] = "waiting_for_row_target"
        post_marker_start_monotonic = final_marker_completion_monotonic
        if not math.isfinite(post_marker_start_monotonic):
            raise RuntimeError("Monotonic clock was invalid after marker transmission")
        post_marker_deadline_monotonic = (
            post_marker_start_monotonic + post_marker_deadline_s
        )
        post_marker_target_achieved = False
        while True:
            post_marker_poll_started = float(monotonic_clock())
            current_count = observed_count("post_marker_horizon")
            row_progress["post_marker_poll_count"] += 1
            if current_count < 0 or current_count < last_count:
                row_progress["count_inconsistencies"].append({
                    "stage": "post_marker_horizon",
                    "previous_count": last_count,
                    "current_count": current_count,
                })
                raise RuntimeError(
                    "BrainFlow board-data count regressed during the post-marker horizon"
                )
            last_count = current_count
            row_progress["post_marker_achieved_count"] = current_count
            row_progress["post_marker_progress_rows"] = (
                current_count - final_marker_complete_count
            )
            if current_count >= post_marker_target_count:
                post_marker_target_achieved = True
                row_progress["post_marker_horizon_status"] = "established"
                lifecycle["events"].append("post_marker_row_horizon_established")
                break
            post_marker_now = float(monotonic_clock())
            if (
                not math.isfinite(post_marker_now)
                or post_marker_now < post_marker_start_monotonic
            ):
                raise RuntimeError("Monotonic clock was invalid during post-marker polling")
            if post_marker_now >= post_marker_deadline_monotonic:
                row_progress["post_marker_horizon_status"] = (
                    "deadline_reached_without_target"
                )
                break
            sleep_fn(min(
                post_marker_deadline_monotonic - post_marker_now,
                max(
                    0.0,
                    post_marker_poll_started + poll_interval_max_s - post_marker_now,
                ),
            ))

        pre_read_wall = float(wall_clock())
        pre_read_monotonic = float(monotonic_clock())
        observed_stream_elapsed_s = pre_read_monotonic - stream_start_invocation_monotonic
        if not math.isfinite(observed_stream_elapsed_s) or observed_stream_elapsed_s < 0:
            raise RuntimeError("Observed stream elapsed time is invalid")
        elapsed_stream_samples = max(
            1,
            int(math.ceil(metadata["sampling_rate_hz"] * observed_stream_elapsed_s)),
        )
        available_samples = observed_count("final_evidence_read")
        if available_samples < last_count:
            row_progress["count_inconsistencies"].append({
                "stage": "final_evidence_read",
                "previous_count": last_count,
                "current_count": available_samples,
            })
            raise RuntimeError(
                "BrainFlow board-data count regressed before the final evidence read"
            )
        guarded_nominal_request = elapsed_stream_samples + request_guard_rows
        max_samples = min(
            MAX_RETURNED_EVIDENCE_SAMPLES,
            max(guarded_nominal_request, available_samples),
        )
        row_progress["available_samples_before_read"] = available_samples
        row_progress["guarded_nominal_request"] = guarded_nominal_request
        row_progress["requested_max_samples"] = max_samples
        data = board.get_current_board_data(max_samples)
        available_samples_after_read = observed_count("post_evidence_read")
        row_progress["available_samples_after_read"] = available_samples_after_read
        if available_samples_after_read < available_samples:
            row_progress["count_inconsistencies"].append({
                "stage": "post_evidence_read",
                "previous_count": available_samples,
                "current_count": available_samples_after_read,
            })
            raise RuntimeError(
                "BrainFlow board-data count regressed across the final evidence read"
            )
        post_read_wall = float(wall_clock())
        post_read_monotonic = float(monotonic_clock())
        if (
            not math.isfinite(post_read_monotonic)
            or post_read_monotonic < pre_read_monotonic
        ):
            raise RuntimeError("Monotonic clock was invalid across board-data read")
        report["stream_timing"].update({
            "pre_read_wall_time_s": pre_read_wall,
            "pre_read_monotonic_time_s": pre_read_monotonic,
            "post_read_wall_time_s": post_read_wall,
            "post_read_monotonic_time_s": post_read_monotonic,
            "read_call_duration_s": post_read_monotonic - pre_read_monotonic,
        })
        lifecycle["collection_bounded"] = True
        lifecycle["collection_duration_s"] = duration
        lifecycle["nominal_capture_window_s"] = (
            duration + spacing * max(0, len(PROBE_MARKER_BYTES) - 1)
        )
        lifecycle["observed_stream_elapsed_s"] = observed_stream_elapsed_s
        lifecycle["capture_window_s"] = observed_stream_elapsed_s
        lifecycle["elapsed_stream_samples"] = elapsed_stream_samples
        lifecycle["capture_guard"] = {
            "daisy_pair_samples": DAISY_PAIR_GUARD_SAMPLES,
            "transport_duration_s": TRANSPORT_GUARD_DURATION_S,
            "transport_samples": transport_guard_samples,
            "total_samples": DAISY_PAIR_GUARD_SAMPLES + transport_guard_samples,
        }
        lifecycle["required_samples_before_evidence_bound"] = guarded_nominal_request
        lifecycle["maximum_samples"] = max_samples
        lifecycle["events"].append("bounded_buffer_collected")

        decoded, rows, window = _decode_buffer(
            data,
            metadata,
            requested_max_samples=max_samples,
            required_samples_before_bound=guarded_nominal_request,
            available_samples_before_read=available_samples,
            available_samples_after_read=available_samples_after_read,
            relevant_interval_start_count=int(row_progress["first_marker_pre_count"]),
            relevant_interval_target_count=post_marker_target_count,
            relevant_interval_target_achieved=post_marker_target_achieved,
        )
        row_progress["relevant_interval_clipped"] = window["relevant_interval_clipped"]
        row_progress["evidence_bound_status"] = window["evidence_bound_status"]
        report["decoded_observations"] = decoded
        report["raw_aux_observation_rows"] = rows
        report["returned_window_evidence"] = window
        observed = tuple(item["marker_byte"] for item in decoded)
        comparison = evaluate_marker_sequence(PROBE_MARKER_BYTES, observed)
        report["observed_marker_bytes"] = comparison["observed"]
        report["marker_sequence_exact_match"] = comparison["exact_match"]
        failure_classification, classified_reason = _failure_classification(
            comparison, window
        )
        if (
            not post_marker_target_achieved
            and failure_classification in {
                "marker_sequence_observed",
                "marker_observation_absent_after_adequate_row_horizon",
            }
        ):
            failure_classification = "post_marker_evidence_insufficient"
            classified_reason = (
                "bounded post-marker row-progress horizon was not established; "
                "marker transport and root cause remain unresolved"
            )
        report["failure_classification"] = failure_classification
        passed = failure_classification == "marker_sequence_observed"
        report["exact_match"] = passed
        report["status"] = "passed" if passed else "failed"
        report["failure_reason"] = classified_reason or comparison["failure_reason"]
    except Exception as exc:
        primary_failure = exc
        report["status"] = "failed"
        report["exact_match"] = False
        if isinstance(exc, _ProbeFailure):
            report["failure_reason"] = exc.reason
            report["failure_classification"] = exc.classification
        else:
            report["failure_reason"] = f"{type(exc).__name__}: {exc}"
            report["failure_classification"] = "diagnostic_runtime_failure"
    finally:
        if board is not None and not stream_state_proven_stopped:
            try:
                manager._stop_physical_stream_for_lifecycle(
                    "cyton_brainflow_wireless_marker_after_collection"
                )
                stopped_after_collection = not getattr(manager, "_physical_streaming", True)
                if not stopped_after_collection:
                    raise RuntimeError("Post-collection stopped state was not proven")
                stream_state_proven_stopped = True
                lifecycle["events"].append("stream_stopped")
            except Exception as exc:
                lifecycle["cleanup_failures"].append(
                    f"stop: {type(exc).__name__}: {exc}"
                )
        elif board is not None:
            stopped_after_collection = True

        if board is not None and stopped_after_collection:
            try:
                board.get_board_data()
                lifecycle["events"].append("post_stop_buffer_drained")
            except Exception as exc:
                lifecycle["cleanup_failures"].append(
                    f"drain: {type(exc).__name__}: {exc}"
                )
                stopped_after_collection = False

        if board is not None and marker_mode_established and stopped_after_collection:
            try:
                manager.send_stopped_cyton_command(
                    "/0",
                    response_kind="default_set",
                    provenance="cyton_brainflow_wireless_marker_restore_default",
                )
                verification = manager.query_stopped_cyton_mode(
                    provenance="cyton_brainflow_wireless_marker_verify_default"
                )
                if not verification.get("mode_verified") or verification.get("board_mode") != "default":
                    raise RuntimeError("Default Cyton mode restoration was not verified")
                lifecycle["default_mode_restored"] = True
                lifecycle["events"].append("default_mode_restored_and_verified")
            except Exception as exc:
                lifecycle["cleanup_failures"].append(
                    f"restore: {type(exc).__name__}: {exc}"
                )

        try:
            release = await manager.stop()
            if release.get("status") not in {"stopped", "already_stopped"}:
                raise RuntimeError(str(release.get("error") or release))
            lifecycle["release_confirmed"] = True
            lifecycle["events"].append("session_released")
        except Exception as exc:
            lifecycle["cleanup_failures"].append(
                f"release: {type(exc).__name__}: {exc}"
            )

        if lifecycle["cleanup_failures"]:
            cleanup_reason = "; ".join(lifecycle["cleanup_failures"])
            report["status"] = "failed"
            report["exact_match"] = False
            report["failure_classification"] = (
                "cleanup_or_board_state_uncertainty"
            )
            report["failure_reason"] = (
                f"{report['failure_reason']}; cleanup: {cleanup_reason}"
                if report.get("failure_reason")
                else f"cleanup: {cleanup_reason}"
            )
        elif primary_failure is not None:
            report["status"] = "failed"
            report["exact_match"] = False

    report["completed_at"] = datetime.now(timezone.utc).isoformat()
    return report


async def execute_real_wireless_marker_probe(
    *,
    serial_port: str,
    collection_duration_s: float = DEFAULT_COLLECTION_DURATION_S,
) -> dict[str, Any]:
    """Connect one real manager and execute the QC-only probe."""

    manager = BrainFlowManager()
    try:
        await manager.start(serial_port=serial_port, emulator=False)
    except Exception as exc:
        report = _base_report(manager)
        report["serial_port_label"] = str(serial_port)
        report["brainflow_identity"] = _brainflow_identity(BoardShim)
        report["failure_reason"] = f"hardware startup failed: {type(exc).__name__}: {exc}"
        report["completed_at"] = datetime.now(timezone.utc).isoformat()
        return report
    return await run_wireless_marker_probe(
        manager,
        collection_duration_s=collection_duration_s,
    )


__all__ = [
    "CLASSIFICATION",
    "DAISY_PAIR_GUARD_SAMPLES",
    "DEFAULT_COLLECTION_DURATION_S",
    "MAX_RETURNED_EVIDENCE_SAMPLES",
    "PROBE_MARKER_BYTES",
    "REPORT_SCHEMA_VERSION",
    "TRANSPORT_GUARD_DURATION_S",
    "evaluate_marker_sequence",
    "execute_real_wireless_marker_probe",
    "run_wireless_marker_probe",
]
