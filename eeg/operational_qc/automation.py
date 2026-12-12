"""Attempt-bound Main operational QC after finalized SD attachment."""

from __future__ import annotations

import json
import logging
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.openbci_sd import inspect_openbci_cyton_daisy_sd, normalize_openbci_sd_events
from eeg.acquisition.semantic_markers import SEMANTIC_MARKER_PROTOCOL_VERSION
from eeg.acquisition.io import append_jsonl
from eeg.acquisition.recording_integrity import build_sd_integrity_artifacts
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.contracts.acquisition import RecordingQualityFlag, SemanticFrameRetryPolicy
from eeg.contracts.canonical_json import file_sha256, always_full_rehash
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from eeg.extraction.boundaries import match_boundaries
from eeg.extraction.contracts import ExtractionError
from eeg.extraction.feasibility import assess_run_feasibility
from eeg.extraction.integrity import ScientificRows, read_live, read_sd
from eeg.extraction.ordinary import _expected_epochs
from eeg.extraction.sd_corrupt_rows import CHIP_COLUMNS
from eeg.extraction.sd_selection import normalize_fit
from eeg.phantom_impedance_qc import build_phantom_impedance_scan_from_summary
from eeg.research_provenance import (
    ResearchProvenanceError,
    ResearchProvenanceStore,
    verify_raw_inventory,
)
from eeg.rail_detection import rail_channel_mask
from emulators.provisional_sd import normalize_provisional_sd_events, parse_provisional_sd_file
from emulators.semantic_event_normalization import (
    START_DELIMITER_ANCHOR_POLICY,
    MarkerByteObservation,
    SourcePath,
    normalize_marker_observations,
)
from vr.refresh_state import policy_profile

from .board_clock_rates import build_board_clock_display_rates_evidence
from .clock_timing_metrics import main_clock_timing_metrics
from .live_corrupt_copies import EVIDENCE_KEY as LIVE_COPIES_KEY
from .live_corrupt_copies import copy_rows_touching, live_copies_of_flagged_card_rows
# kept under its old name for the offline D-102 replay tool (same function, now in one place)
from .clock_timing_metrics import percentile_nearest as _percentile_nearest  # noqa: F401
from .main_run import (
    MainRunOperationalQCError,
    _validate_attempt_authorities,
    publish_main_run_operational_qc,
    verify_main_run_operational_qc,
)


CHANNELS = [f"CH{index}" for index in range(1, 17)]
logger = logging.getLogger(__name__)

#: the headset's confirmed rate must be within 0.5 Hz of the requested rate. The one
#: value the runtime itself applies (the Main refresh-adherence policy), read, never copied
#: (review finding Q-05: QC compared the USB read for exact equality).
REFRESH_MATCH_TOLERANCE_HZ = float(
    policy_profile("experiment1_main_refresh_adherence").thresholds["nominal_tolerance_hz"]
)
#: The 96 boundaries of a Main Run (sequence indices 0-95).
BOUNDARY_INDICES = frozenset(range(96))

#: Review finding Q-06: only these errors, raised while the evidence is derived, are a fact
#: about the recorded Run (a malformed, missing or refused recording) and become a "not
#: evaluable" QC record. Anything else (out of memory, a full disk, an I/O fault, a software
#: defect such as AttributeError) is a software fault: no QC record is published, the attempt
#: stays QC_RUNNING, and the QC is tried again.
EVIDENCE_ERRORS = (ExtractionError, ResearchProvenanceError, ValueError, KeyError, IndexError, TypeError)
SOFTWARE_FAULT_REASON_CODE = "main_qc_software_fault"
#: Append-only: one line per fault, never rewritten, so a fault that keeps coming back is
#: visible as many faults (review).
SOFTWARE_FAULT_FILENAME = "qc_software_fault.jsonl"
SOFTWARE_FAULT_SCHEMA = "main_run_operational_qc_software_fault.v2"
#: There is no timer. The retry is ``reconcile_main_operational_qc``, run on each Main status
#: read (``GET /api/experiments/experiment1.v1/main-run``) and after each slot's acquisition; it
#: skips an attempt until this long after its last recorded fault, so one fault does not re-run
#: a QC derivation of about a minute on every status read. A direct call (SD attach, a
#: morning-after import naming the Run) always tries again.
SOFTWARE_FAULT_RETRY_AFTER_S = 600.0
#: repairs one chip's channels only (``eeg/extraction/sd_corrupt_rows.py``); these are the
#: rail-mask bits of each chip's 8 channels.
CHIP_CHANNEL_BITS = {
    chip: sum(1 << channel for channel in range(columns.start, columns.stop))
    for chip, columns in CHIP_COLUMNS.items()
}
_ALL_CHANNEL_BITS = (1 << 16) - 1
#: D-155 (the human researcher, 2026-11-30): every marker frame is sent twice (one initial frame
#: and one whole-frame resend, the acquisition contract's own number). On one recording,
#: identical copies from these attempts, at most one each, are one valid frame, not a conflict.
SENT_FRAME_ATTEMPTS = frozenset(range(1, SemanticFrameRetryPolicy().max_frame_attempts + 1))


def marker_copy_violation_ids(events) -> set[int]:
    """Event ids whose copies on one recording are not the designed sends (D-155).

    A violation is more copies than :data:`SENT_FRAME_ATTEMPTS`, a repeated attempt number, or an
    attempt outside it. Only the valid frames the alignment itself uses are counted (valid
    checksum, current protocol, start-delimiter anchor). A payload difference or a copy marked
    HARD_CONFLICT is not judged here: the alignment's ``conflicting_event_ids`` holds it."""

    attempts: dict[tuple, list[int]] = {}
    for event in events:
        if not (
            event.checksum_valid
            and event.protocol_version == SEMANTIC_MARKER_PROTOCOL_VERSION
            and event.anchor_policy == START_DELIMITER_ANCHOR_POLICY
        ):
            continue
        attempts.setdefault((event.source_path, event.identity_key), []).append(int(event.transmission_attempt))
    return {
        key[2]
        for (_source, key), numbers in attempts.items()
        if len(numbers) > len(SENT_FRAME_ATTEMPTS)
        or len(set(numbers)) != len(numbers)
        or not set(numbers) <= SENT_FRAME_ATTEMPTS
    }


def main_qc_marker_conflicts(alignment: dict, copy_violation_ids) -> bool:
    """Main QC's marker conflict (policy v5, D-155): a payload conflict, an ambiguous id, or a
    copy that is not one of the two sends. Identical copies from attempts 1 and 2 are not a
    conflict, although the shared alignment lists them in ``duplicate_event_ids``.

    Without copy evidence (``None``) every duplicate counts, as under v4 (fail closed)."""

    if copy_violation_ids is None:
        copy_violation_ids = alignment.get("duplicate_event_ids")
    return bool(
        alignment.get("conflicting_event_ids")
        or alignment.get("ambiguous_event_ids")
        or copy_violation_ids
    )


def _normalized_marker_events(attempt: Path, sd_path: Path, sd_source_kind: str) -> tuple:
    """Both recordings' normalised marker frames, labelled with transmission attempts exactly as
    the SD alignment labels them (``RunBundleFinalizer._phase4b_result``). That method keeps the
    normalised events to itself and is not this module's to change, so its input reading is
    repeated here, with the same normalisers; the alignment's own output is not changed."""

    artifacts = resolve_run_artifacts(attempt)
    attempt_by_frame_index: dict[int, int] = {}
    semantic = artifacts.semantic_evidence
    for item in _jsonl(semantic) if semantic is not None and semantic.exists() else []:
        for sent in item.get("attempts", []):
            start = sent.get("scheduled_start_frame_index")
            end = sent.get("scheduled_end_frame_index")
            if start is not None and end is not None:
                for frame_index in range(int(start), int(end) + 1):
                    attempt_by_frame_index[frame_index] = int(sent.get("attempt_number") or 1)
    if sd_source_kind == "emulator_provisional":
        sd_events = normalize_provisional_sd_events(
            parse_provisional_sd_file(sd_path), transmission_attempt_by_frame_index=attempt_by_frame_index,
        ).events
    elif sd_source_kind == "physical_openbci_cyton_daisy":
        sd_events = normalize_openbci_sd_events(
            inspect_openbci_cyton_daisy_sd(sd_path).rows,
            transmission_attempt_by_frame_index=attempt_by_frame_index,
        ).events
    else:
        raise ValueError(f"Unsupported authoritative SD source kind: {sd_source_kind}")
    observations = []
    path = artifacts.wireless_marker_observations
    for position, item in enumerate(_jsonl(path) if path is not None and path.exists() else []):
        frame_index = int(item["authoritative_frame_index"])
        observations.append(MarkerByteObservation(
            marker_byte=int(item["marker_byte"]),
            source_path=SourcePath.WIRELESS,
            source_position=position,
            wireless_packet_index=int(item["wireless_packet_index"]),
            wireless_package_counter=int(item["wireless_packet_counter"]),
            host_observation_time=item.get("host_observation_timestamp_s"),
            host_clock_domain=item.get("host_clock_domain"),
            transmission_attempt=attempt_by_frame_index.get(frame_index),
        ))
    return (*sd_events, *normalize_marker_observations(observations).events)


def _json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain one object")
    return value


def _jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _raw_path(attempt: Path, manifest: dict, role: str, name: str | None = None) -> Path:
    values = [
        attempt / item["relative_path"]
        for item in manifest["operational_metadata"]["raw_files"]
        if item.get("role") == role and (name is None or Path(item["relative_path"]).name == name)
    ]
    if len(values) != 1:
        raise ValueError(f"Exact {role} source is absent or ambiguous")
    return values[0]


def d96_flagged_channel_masks(repairs) -> dict[int, int]:
    """Persisted row index -> rail-mask bits of the chip(s) flagged on that row.

    Read from ``ScientificRows.sd_repairs`` (one item per flagged row and chip). A repair item
    that names no known chip fails closed (a ``ValueError``, so the Run is not evaluable).
    """

    masks: dict[int, int] = {}
    for item in repairs or ():
        row = item.get("persisted_row_index")
        if row is None:
            continue
        chip = item.get("chip")
        if chip not in CHIP_CHANNEL_BITS:
            raise ValueError(f"D-96 repair at row {row} names an unknown chip {chip!r}")
        masks[int(row)] = masks.get(int(row), 0) | CHIP_CHANNEL_BITS[chip]
    return masks


def _epoch_source(
    rows: ScientificRows, selection: dict, *, d96_flagged_channels=None, live_corrupt_copies=None,
) -> dict:
    """The per-window counts the Main QC hard checks read.

    ``d96_flagged_channels`` (SD only) persisted row index -> the rail-mask bits of the chip
    the detector flagged as corrupt on that row (``d96_flagged_channel_masks``). Those
    channels' rail flags are not counted (review finding Q-04) the stock index flags a rail
    the raw, corrupt bytes, but repairs an isolated corrupt row and makes a window with two
    or more in a row not evaluable on SD, which the floor then judges. Only the
    flagged chip's channels are left out, in the raw rail mask and in the value scan (the
    other chip is never touched; review). A rail on the other chip's channels
    of a flagged row, or on any channel of any other row, still fails.

    ``live_corrupt_copies`` (live only, pm577) live persisted row index -> the D-96-flagged card
    rows that row is an exact radio copy of (``live_copies_of_flagged_card_rows``). The live
    window lists the ones inside it under ``corrupt_card_row_copies``; the Main QC hard check
    ``wireless_corrupt_card_row_copies`` (policy v8, pm623) fails a retained epoch holding two or
    more of them in a row; an isolated one is repaired by the extraction (P:115). A run of
    adjacent copies touching the window is listed whole, also its rows past the window edge
    (PM ruling pm630, as the card rule counts a run touching the slice).
    """

    start, end = int(selection.get("start") or 0), int(selection.get("end") or 0)
    values = rows.values[start:end]
    source_map = rows.source_map[start:end]
    flags = source_map["quality_status_bitmask"] if len(source_map) else np.asarray([], dtype=np.uint32)
    source_indices = source_map["source_row_index"] if len(source_map) else np.asarray([], dtype=np.int64)
    duplicate_mask = int(RecordingQualityFlag.DUPLICATE_TIMESTAMP)
    placeholder_mask = int(RecordingQualityFlag.PLACEHOLDER_COMPATIBILITY)
    gap_mask = int(RecordingQualityFlag.PACKET_GAP)
    skipped = {
        int(index): int(bits)
        for index, bits in dict(d96_flagged_channels or {}).items()
        if start <= int(index) < end
    }
    checked_bits = np.asarray(
        [_ALL_CHANNEL_BITS & ~skipped.get(start + offset, 0) for offset in range(len(source_map))],
        dtype=np.uint32,
    )
    rail_masks = (
        source_map["rail_channel_mask"].astype(np.uint32) & checked_bits
        if len(source_map)
        else np.asarray([], dtype=np.uint32)
    )
    return {
        "sample_count": int(selection.get("count") or 0),
        "channels": CHANNELS,
        "finite": bool(values.ndim == 2 and values.shape[1:] == (16,) and np.isfinite(values).all()),
        "prohibited_placeholders": int(np.count_nonzero(flags & placeholder_mask)),
        "duplicate_rows": int(len(source_indices) - len(np.unique(source_indices)))
        + int(np.count_nonzero(flags & duplicate_mask)),
        "unrecoverable_gaps": int(np.count_nonzero(source_map["discontinuity_id"] >= 0))
        + int(np.count_nonzero(flags & gap_mask)),
        "rail_or_saturation": bool(
            np.count_nonzero(rail_masks)
            or (
                values.size
                and any(
                    rail_channel_mask(row) & _ALL_CHANNEL_BITS & ~skipped.get(start + offset, 0)
                    for offset, row in enumerate(values)
                )
            )
        ),
        #: Rows in this window on which one chip's channels were not rail-checked (flagged).
        "d96_flagged_rows_not_rail_checked": len(skipped),
    } | ({} if live_corrupt_copies is None else {
        LIVE_COPIES_KEY: [
            item
            for index in copy_rows_touching(live_corrupt_copies, start, end)
            for item in live_corrupt_copies[index]
        ],
    })


def _event_step(boundary: dict, name: str) -> dict | None:
    return next((item for item in boundary.get("events") or [] if item.get("step") == name), None)


def _refresh_evidence(runtime: dict) -> tuple[dict, dict]:
    results = list(runtime.get("quest_refresh_results") or [])
    boundary_events = [
        ((item.get("payload") or {}).get("compact_boundary") or {})
        for item in runtime.get("events") or []
        if item.get("type") == "quest_refresh_upcoming_epoch_ready"
    ]
    by_index = {int(item.get("sequence_index", -1)): item for item in results}
    compact = {int(item.get("sequence_index", -1)): item for item in boundary_events}
    complete_indices = set(range(96))
    requests = set(by_index) == complete_indices and all(
        item.get("request_id") and item.get("requested_target_rate_hz") is not None
        for item in by_index.values()
    )
    webxr = requests and all(item.get("verification_status") == "verified" for item in by_index.values())
    adb = requests and all(
        item.get("adb_active_mode_hz") is not None
        and abs(float(item["adb_active_mode_hz"]) - float(item["requested_target_rate_hz"]))
        <= REFRESH_MATCH_TOLERANCE_HZ
        for item in by_index.values()
    )
    retained_adherence_complete = len(results) == 96 and set(by_index) == complete_indices and all(
        str(item.get("retained_adherence_status") or "").strip().lower() == "adherent"
        and not bool(
            item.get("abort_run_requested")
            or (item.get("threshold_status") or {}).get("abort_run_requested")
        )
        for item in by_index.values()
    )
    compact_complete = set(compact) == complete_indices and all(
        item.get("excluded_boundary_complete") is True
        and item.get("retained_started") is True
        and item.get("active_operations_inside_retained") is False
        for item in compact.values()
    )
    screenshots = compact_complete and all(
        bool(((_event_step(item, "screenshot_capture_verified") or {}).get("evidence") or {}).get("capture_completed"))
        for item in compact.values()
    )
    white = compact_complete and all(
        _event_step(item, "pure_white_restored") is not None for item in compact.values()
    )
    # G6 (Main QC v6): every epoch's boundary carries the headset's acknowledgement that
    # the evidence panel was hidden, reporting it not visible (conductor
    # ``_confirm_evidence_overlay_hidden``, ``pure_white_restored`` evidence; settling is timed
    # from that confirmation). An epoch without it fails; records made before v6 have none.
    def _overlay_hidden(item: dict) -> bool:
        ack = ((_event_step(item, "pure_white_restored") or {}).get("evidence") or {}).get(
            "evidence_overlay_hidden_ack"
        )
        return (
            isinstance(ack, dict) and ack.get("required") is True
            and ack.get("evidence_overlay_visible") is False
        )

    epochs_without_hidden_ack = sorted(
        index for index in complete_indices if index not in compact or not _overlay_hidden(compact[index])
    )
    overlay_hidden_acknowledged = compact_complete and not epochs_without_hidden_ack
    # eeg-review R5 (Main QC v6): every epoch's refresh result was judged by the v6
    # retained-window rule (D-161 definition A, D-164). A browser-evidenced window names both
    # rules; the emulator's synthetic window (no page) names the coverage rule only.
    from vr.refresh_verification import RETAINED_COVERAGE_RULE, RETAINED_WINDOW_VERIFICATION_RULE

    def _rule_current(item: dict) -> bool:
        status = item.get("threshold_status") if isinstance(item.get("threshold_status"), dict) else {}
        coverage = status.get("retained_coverage") if isinstance(status.get("retained_coverage"), dict) else {}
        if coverage.get("coverage_rule") != RETAINED_COVERAGE_RULE:
            return False
        if coverage.get("source") == "synthetic_emulator_state":
            # eeg-review N4: a Main Run never takes this branch. Main cannot start without the
            # hardware headset (MainExperimentAuthority.status blocks with "Real Quest hardware
            # is required" and prepare_start refuses on any block; eeg/acquisition/
            # main_experiment.py), and the coordinator writes this source only in emulator mode
            # with its deterministic synthetic bundle (QuestRefreshCoordinator._retained_coverage,
            # vr/refresh_verification.py). Only the emulator and synthetic test campaigns reach it.
            return True
        verification = status.get("retained_window_verification")
        return isinstance(verification, dict) and verification.get("rule") == RETAINED_WINDOW_VERIFICATION_RULE

    epochs_judged_by_an_older_rule = sorted(
        index for index in complete_indices if index not in by_index or not _rule_current(by_index[index])
    )
    retained_window_rule_current = len(results) == 96 and not epochs_judged_by_an_older_rule
    required_steps = {
        "semantic_or_timestamp_observed", "board_marker_ready", "retained_condition_started"
    }
    readiness = compact_complete and all(
        required_steps.issubset({event.get("step") for event in item.get("events") or []})
        for item in compact.values()
    )

    # Review finding Q-07: every limit row (10-15) is judged on all 96 boundaries. A row whose
    # value is missing at any boundary has no observed value, so its limit fails; before, a
    # boundary without the event was skipped and a minimum (row 15) could pass on one value.
    values = [boundary_timing_values(compact[index]) for index in sorted(compact)]
    complete = set(compact) == BOUNDARY_INDICES

    def _row(key: str, reduce, *, rate_changed: bool | None = None):
        if not complete:
            return None
        rows = [
            item for item in values
            if rate_changed is None or item["rate_changed"] is rate_changed
        ]
        observed = [item[key] for item in rows]
        if not observed or any(value is None for value in observed):
            return None
        return reduce(observed)

    return (
        {
            "requests_present": requests,
            "webxr_completion_present": webxr,
            "adb_active_mode_present": adb,
            "screenshots_present": screenshots,
            "white_scene_restored": white,
            "readiness_before_retained_start": readiness,
            "no_post_start_operations": compact_complete,
            "retained_adherence_complete": retained_adherence_complete,
            "evidence_overlay_hidden_acknowledged": overlay_hidden_acknowledged,
            # which epochs lack it (per-epoch record on the QC evidence)
            "epochs_without_evidence_overlay_hidden_ack": epochs_without_hidden_ack,
            "retained_window_rule_current": retained_window_rule_current,
            "epochs_judged_by_an_older_retained_rule": epochs_judged_by_an_older_rule,
        },
        {
            "maximum_changed_rate_boundary_s": _row("boundary_s", max, rate_changed=True),
            "maximum_same_rate_boundary_s": _row("boundary_s", max, rate_changed=False),
            "maximum_adb_verification_s": _row("adb_verification_s", max),
            "maximum_screenshot_s": _row("screenshot_s", max),
            "marker_timestamp_readiness_s": _row("marker_timestamp_readiness_s", max),
            "post_restoration_settling_s": _row("post_restoration_settling_s", min),
        },
    )


def boundary_timing_values(boundary: dict) -> dict:
    """The values limit rows 10-15 read from one boundary, ``None`` where the boundary lacks one."""

    events = boundary.get("events") or []
    result = {
        "rate_changed": bool(boundary.get("rate_changed")),
        "boundary_s": None,
        "adb_verification_s": None,
        "screenshot_s": None,
        "marker_timestamp_readiness_s": None,
        "post_restoration_settling_s": None,
    }
    if not events:
        return result
    start = float(events[0]["monotonic_s"])
    result["boundary_s"] = float(events[-1]["monotonic_s"]) - start
    adb_event = _event_step(boundary, "adb_mode_verified")
    screenshot_event = _event_step(boundary, "screenshot_capture_verified")
    overlay_event = _event_step(boundary, "evidence_overlay_displayed")
    semantic_event = _event_step(boundary, "semantic_or_timestamp_observed")
    marker_event = _event_step(boundary, "board_marker_ready")
    settled_event = _event_step(boundary, "post_restoration_settled")
    request_event = _event_step(boundary, "refresh_request_completed")
    if adb_event:
        # row 12 runs from the refresh command to the headset's first
        # matching read, recorded by the bridge as ``adb_verification_time_s``.
        # Records made before lack it and keep the older boundary-clock measure.
        measured = (adb_event.get("evidence") or {}).get("adb_verification_time_s")
        if isinstance(measured, (int, float)) and not isinstance(measured, bool):
            result["adb_verification_s"] = float(measured)
        else:
            result["adb_verification_s"] = float(adb_event["monotonic_s"]) - float((request_event or events[0])["monotonic_s"])
    if screenshot_event:
        result["screenshot_s"] = float(screenshot_event["monotonic_s"]) - float((overlay_event or events[0])["monotonic_s"])
    if semantic_event and marker_event:
        result["marker_timestamp_readiness_s"] = float(marker_event["monotonic_s"]) - float(semantic_event["monotonic_s"])
    observed = ((settled_event or {}).get("evidence") or {}).get("observed_s")
    if isinstance(observed, (int, float)) and not isinstance(observed, bool):
        result["post_restoration_settling_s"] = float(observed)
    return result


def _load_declared_rates():
    """The declared display-rate record (pm256, F), through its one loader (lane L1)."""

    from eeg.analysis.declared_rates import load_declared_rates

    return load_declared_rates()


def board_rate_hz_vs_host_of(prepared: Any) -> float | None:
    """The Run's board rate against the host clock, as the extraction measured it.

    ``host_placement.board_rate_hz_vs_host`` of the extraction's own placement (the
    ``assess_run_feasibility`` slices QC already runs): card rows per host CLOCK_MONOTONIC
    second over gap-free intervals, from the marker send times paired with card rows
    (``eeg.extraction.host_placement.board_model``; pm258). ``None`` when the Run was not
    placed (a refused Run, or the legacy live-clock basis); the check then fails closed.
    """

    block = getattr(prepared, "host_placement_block", None)
    if not isinstance(block, dict):
        return None
    value = block.get("board_rate_hz_vs_host")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def board_clock_display_rates_evidence(
    run_id: str, runtime: dict, board_rate_hz_vs_host: float | None, condition_sequence: list | None = None,
) -> dict:
    """The board-clock display-rate block (``board_clock_display_rates``) of the QC evidence.

    Beside the clock-timing limits: the Run's board rate against the host clock
    (``board_rate_hz_vs_host_of``; never the card fit) converts each window's measured
    headset rate to the board clock; ``main_run`` judges the Run mean against the declared rate.
    ``condition_sequence`` is the Run's own schedule (manifest ``scientific_identity``): each
    condition it shows must have a verified measured window (E1/M5/S7).
    """

    return build_board_clock_display_rates_evidence(
        run_id=run_id,
        quest_refresh_results=runtime.get("quest_refresh_results") or [],
        board_rate_hz_vs_host=board_rate_hz_vs_host,
        declared_loader=_load_declared_rates,
        condition_sequence=condition_sequence,
    )


def _impedance_scan(attempt: Path, manifest: dict, phase: str) -> dict:
    relative = manifest["operational_metadata"]["impedance"].get(f"{phase}flight_ref")
    if not relative:
        raise ValueError(f"{phase}flight impedance evidence is absent")
    value = _json(attempt / relative)
    if value.get("schema_version") == "experiment1_phantom_impedance_scan.v2":
        return value
    summary = value.get("summary") or {}
    identity = manifest["scientific_identity"]
    return build_phantom_impedance_scan_from_summary(
        summary,
        phase=f"{phase}flight",
        run_identity=identity["run_id"],
        attempt_identity=identity["attempt_id"],
        purpose=identity["purpose"],
        board_identity="recorded_in_channel_transactions",
        firmware_identity="recorded_in_channel_transactions",
        operator_identity=str(value.get("operator_notes") or "recorded_operator"),
    )


def derive_main_operational_qc_evidence(attempt_dir: str | Path) -> dict:
    """Derive the established Main QC contract from exact inventoried Run bytes."""

    attempt = Path(attempt_dir)
    store = ResearchProvenanceStore(attempt.parents[3])
    manifest = store.load(attempt)
    raw = verify_raw_inventory(attempt, manifest, trust_unchanged_files=False)
    identity = manifest["scientific_identity"]
    if identity["purpose"] != "MAIN_EXPERIMENT":
        raise ValueError("Operational Main QC requires a Main attempt")
    runtime_path = _raw_path(attempt, manifest, "host_events", "protocol_runtime.json")
    wireless_path = _raw_path(attempt, manifest, "wireless", "continuous_eeg.csv")
    sd_path = _raw_path(attempt, manifest, "sd")
    sd_source_kind = resolve_run_artifacts(attempt).sd_source_kind
    runtime = _json(runtime_path)
    host = attempt / "raw" / "host_events"
    semantic_path = host / "semantic_markers" / "evidence.v2.jsonl"
    condition_path = host / "condition_events.v2.jsonl"
    live_integrity = attempt / "raw" / "wireless" / "recording_integrity"
    with tempfile.TemporaryDirectory(prefix=".e1mqc-", dir=attempt) as temporary:
        sd_integrity = Path(temporary) / "sd_integrity"
        build_sd_integrity_artifacts(
            sd_path,
            sd_integrity,
            source_kind=sd_source_kind,
        )
        phase4b = RunBundleFinalizer(store.data_root).evaluate_sd_alignment(attempt, sd_path)
        fit = normalize_fit(phase4b)
        expected = _expected_epochs(manifest, semantic_path, condition_path)
        boundaries = match_boundaries(expected, condition_path, semantic_path, identity["run_id"])
        live = read_live(
            wireless_path,
            live_integrity / "wireless_row_index.v1.csv",
            live_integrity / "wireless_summary.v1.json",
        )
        sd = read_sd(
            sd_path,
            sd_integrity / "sd_row_index.v1.csv",
            sd_integrity / "sd_summary.v1.json",
            source_kind=sd_source_kind,
        )
        # the extraction's own placement and refusals, and the floor, from the one
        # shared function the extraction itself runs. The per-epoch checks below read the
        # extraction's own slices (closes review finding Q-03: QC used the live-clock
        # slices, which the extraction refuses for Main). A refused Run has no slices.
        feasibility, prepared = assess_run_feasibility(
            phase4b=phase4b,
            protocol_runtime=runtime,
            fit=fit,
            boundaries=boundaries,
            live=live,
            sd=sd,
            semantic_path=semantic_path,
            observations_path=live_integrity / "wireless_marker_observations.v1.jsonl",
            sd_path=sd_path,
            sd_source_kind=sd_source_kind,
        )
        # pm577: live rows that are radio copies of a D-96-flagged card row (P:115 "every
        # channel valid" on the live stream). The card file is read again only when the
        # detector flagged a row.
        live_copies = live_copies_of_flagged_card_rows(
            live.values, sd_path, sd.sd_repairs,
            require_count_scale=sd_source_kind == "physical_openbci_cyton_daisy",
        )
        epochs = []
        for position, boundary in enumerate(boundaries):
            epochs.append({
                "index": position + 1,
                "condition_hz": int(boundary["condition_hz"]),
                "wireless": _epoch_source(live, prepared.live_selections[position] if prepared else {},
                                          live_corrupt_copies=live_copies),
                "sd": _epoch_source(
                    sd,
                    prepared.sd_selections[position] if prepared else {},
                    d96_flagged_channels=d96_flagged_channel_masks(sd.sd_repairs),
                ),
            })

    semantics = _jsonl(semantic_path)
    frame_types = [item.get("frame_type") for item in semantics]
    semantic_ids = [item.get("semantic_event_id_uint32") for item in semantics]
    alignment = phase4b.get("alignment") or {}
    primary = alignment.get("primary_fit") or phase4b.get("primary_fit") or {}
    residuals = [float(value) for value in primary.get("residuals_seconds") or []]
    host_times = [float(value) for value in primary.get("host_observation_times") or []]
    refresh, refresh_metrics = _refresh_evidence(runtime)
    # D-155 (policy v5): identical copies from the two sends are not a conflict (was: any
    # duplicate). A payload conflict, an ambiguous id or an extra or repeated copy still is.
    conflicts = main_qc_marker_conflicts(
        alignment, marker_copy_violation_ids(_normalized_marker_events(attempt, sd_path, sd_source_kind)),
    )
    match = phase4b.get("run_match") or {}
    run_signature_complete = match.get("state") == "matched_complete"
    # a lost condition onset (``matched_incomplete``) is allowed for attach only
    # Main QC rejects it. The state, the count and the attach's own verdict on the loss
    # (``attachable``: at most 3, never the first or the last) are carried so the check can say so.
    d103 = match.get("d103") if isinstance(match.get("d103"), dict) else {}
    lost_onsets = d103.get("lost_condition_onset_count")
    slot = manifest["operational_metadata"]["allocation_snapshot"]
    accepted = store.accepted_index(trust_unchanged_files=False)["accepted"].get(identity["run_id"])
    raw_sd = next(item for item in raw if item.get("role") == "sd")
    # Review finding Q-13: these values were literal True. Each is now read from the inventory
    # ``verify_raw_inventory`` returned above, which validates the Run manifest and checks every
    # listed raw file's presence, byte size and SHA-256 (and raises, so the QC is "not evaluable",
    # if any fails). The verdict is unchanged; the record now says what was checked.
    inventory = manifest["operational_metadata"]["raw_files"]
    inventory_paths = [item["relative_path"] for item in inventory]
    verified_paths = [item["relative_path"] for item in raw]
    inventory_verified = bool(raw) and verified_paths == inventory_paths
    source_paths = (runtime_path, wireless_path, sd_path)
    return {
        "identity": {
            "run_id": identity["run_id"],
            "attempt_id": identity["attempt_id"],
            "purpose": identity["purpose"],
            "formal_slot": identity["formal_slot"],
            "slot_number": identity["formal_run_number"],
            "sequence_digest": identity.get("sequence_digest"),
            "allocation_slot_entry_digest": identity.get("allocation_slot_entry_digest"),
            "reversal_pair_id": identity.get("reversal_pair_id"),
            "reversal_role": identity.get("reversal_role"),
            "run_manifest_ref": "run_manifest.json",
            "software_git_commit": manifest["operational_metadata"].get("git_commit"),
        },
        "raw_inventory_verified": inventory_verified,
        "reversal_verified": bool(
            identity.get("reversal_pair_id") == slot.get("reversal_pair_id")
            and identity.get("reversal_role") == slot.get("reversal_role")
            and list(identity.get("condition_sequence") or []) == list(slot.get("flat_sequence") or [])
        ),
        "run_signature_complete": run_signature_complete,
        "run_signature_unambiguous": bool(run_signature_complete and not conflicts),
        "run_signature_state": match.get("state"),
        "lost_condition_onset_count": (
            int(lost_onsets) if isinstance(lost_onsets, int) and not isinstance(lost_onsets, bool) else None
        ),
        "lost_onset_attachable": d103.get("attachable") if isinstance(d103.get("attachable"), bool) else None,
        "extraction_feasibility": feasibility,
        "accepted_run_already_exists": accepted is not None,
        "epochs": epochs,
        "sd_source": {
            # The card file is a role of the verified raw inventory (the SD attach wrote it there).
            "attached": raw_sd.get("role") == "sd" and raw_sd["relative_path"] in verified_paths,
            "relative_path": raw_sd["relative_path"],
            "byte_size": raw_sd["byte_size"],
            "sha256": raw_sd["sha256"],
            "bytes_verified": sd_path.stat().st_size == raw_sd["byte_size"],
            "digest_verified": file_sha256(sd_path) == raw_sd["sha256"],
        },
        "markers": {
            "run_start_valid": frame_types.count("RUN_START") == 1,
            "run_end_valid": frame_types.count("RUN_END") == 1,
            "condition_events_complete": frame_types.count("CONDITION_ONSET") == 96,
            "event_ids_complete": len(semantic_ids) == len(set(semantic_ids)) and None not in semantic_ids,
            # Review finding Q-13: only the Run id is compared (was named for all attempt
            # identities); ``retry_resend_valid`` was the same expression as the next field and is
            # removed (v0.12: identical resends are deduplicated; a conflicting payload
            # invalidates the event, which ``no_conflicting_valid_frame`` records).
            "run_identity_matches": runtime.get("run_id") == identity["run_id"],
            "no_conflicting_valid_frame": not conflicts,
            "unambiguous": bool(alignment.get("run_complete") and not conflicts),
        },
        "synchronization_evidence": {
            "affine_fit_available": alignment.get("fit_available") is True,
            "anchors_present": int(alignment.get("matched_event_count") or 0) > 0,
            "epoch_boundaries_unambiguous": all(item.get("boundary_status") == "identified" for item in boundaries),
            # Review finding Q-13: renamed from ``no_wireless_sd_disagreement``. No card-against-live
            # comparison is made here; the value is that the card alignment covered the whole Run
            # with no conflicting or ambiguous event and no copy beyond the two sends (D-155).
            "sd_alignment_complete_without_conflicts": bool(alignment.get("run_complete") and not conflicts),
        },
        "refresh_evidence": refresh,
        "phantom_impedance_scans": {
            "preflight": _impedance_scan(attempt, manifest, "pre"),
            "postflight": _impedance_scan(attempt, manifest, "post"),
        },
        "publication_integrity": {
            # verify_raw_inventory validated the manifest and checked each listed file's presence,
            # byte size and SHA-256 (it raises on any failure), and returned the whole inventory.
            "run_manifest_valid": inventory_verified,
            "raw_files_present": inventory_verified and all((attempt / path).is_file() for path in verified_paths),
            "byte_sizes_verified": inventory_verified,
            "sha256_verified": inventory_verified,
            # The three sources QC reads resolve to exactly one inventoried file each.
            "source_references_resolve": all(path.is_file() for path in source_paths),
        },
        "threshold_metrics": {
            # the synchronization metrics are defined once (clock_timing_metrics; the step 3b
            # information block shows the same five against Main's signed limits)
            **main_clock_timing_metrics(
                alignment=alignment, primary=primary, residuals=residuals, host_times=host_times,
            ),
            **refresh_metrics,
        },
        "board_clock_display_rates": board_clock_display_rates_evidence(
            identity["run_id"], runtime, board_rate_hz_vs_host_of(prepared),
            list(identity.get("condition_sequence") or []) or None,
        ),
    }


def _not_evaluable_evidence(manifest: dict, reason: str) -> dict:
    identity = manifest["scientific_identity"]
    return {
        "identity": {
            "run_id": identity["run_id"],
            "attempt_id": identity["attempt_id"],
            "purpose": identity["purpose"],
            "formal_slot": identity["formal_slot"],
            "slot_number": identity["formal_run_number"],
            "sequence_digest": identity.get("sequence_digest"),
        },
        "required_upstream_evidence_available": False,
        "not_evaluable_reason": str(reason),
    }


def _record_software_fault(attempt: Path, identity: dict, exc: BaseException) -> dict:
    """Keep a software fault out of the QC record: write it beside the attempt and say so."""

    reason = f"{type(exc).__name__}: {exc}"
    logger.error(
        "Main operational QC of %s hit a software fault; no QC record was published and the "
        "attempt stays QC_RUNNING for a retry: %s",
        identity.get("attempt_id"), reason, exc_info=exc,
    )
    previous = read_software_faults(attempt)
    record = {
        "schema_version": SOFTWARE_FAULT_SCHEMA,
        "reason_code": SOFTWARE_FAULT_REASON_CODE,
        "fault_number": len(previous) + 1,
        "run_id": identity.get("run_id"),
        "attempt_id": identity.get("attempt_id"),
        "error_type": type(exc).__name__,
        "message": str(exc),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "recorded_at_epoch_s": time.time(),
        "qc_record_published": False,
        "retry": "automatic",
    }
    fault_written = True
    try:
        append_jsonl(attempt / SOFTWARE_FAULT_FILENAME, record)
    except Exception as write_exc:  # the fault itself may be a full disk
        fault_written = False
        logger.error("The software-fault note for %s could not be written: %s", identity.get("attempt_id"), write_exc)
    return {
        "status": "error",
        "reason_code": SOFTWARE_FAULT_REASON_CODE,
        "reason": (
            "The quality check could not finish because of a software fault, not because of the "
            "recording. Nothing was decided about this Run. It is tried again automatically on a "
            "Main status read at least "
            f"{int(SOFTWARE_FAULT_RETRY_AFTER_S // 60)} minutes after the fault. ({reason}) "
            f"(reason code: {SOFTWARE_FAULT_REASON_CODE})"
        ),
        "run_id": identity.get("run_id"),
        "attempt_id": identity.get("attempt_id"),
        "qc_record_published": False,
        "fault_note_written": fault_written,
        "retryable": True,
    }


def read_software_faults(attempt: str | Path) -> list[dict]:
    """Every software fault recorded for this attempt, oldest first (unreadable lines skipped)."""

    path = Path(attempt) / SOFTWARE_FAULT_FILENAME
    if not path.is_file():
        return []
    faults = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            faults.append(item)
    return faults


def _software_fault_backoff_active(attempt: Path, *, now: float | None = None) -> bool:
    faults = read_software_faults(attempt)
    if not faults:
        return False
    try:
        recorded = float(faults[-1]["recorded_at_epoch_s"])
    except Exception:
        return False
    return ((time.time() if now is None else now) - recorded) < SOFTWARE_FAULT_RETRY_AFTER_S


@always_full_rehash
def finalize_main_operational_qc(
    attempt_dir: str | Path,
    *,
    data_root: str | Path,
    attempt_registry=None,
) -> dict:
    """Publish or reuse exactly one authoritative QC record for one Main attempt."""

    attempt = Path(attempt_dir)
    registry = attempt_registry or AttemptRegistry(data_root)
    store = registry.provenance
    manifest = store.load(attempt)
    identity = manifest["scientific_identity"]
    if identity["purpose"] != "MAIN_EXPERIMENT":
        return {"status": "skipped", "reason": "purpose_not_main_experiment"}
    qc_path = attempt / "qc.json"
    if qc_path.is_file():
        verified = verify_main_run_operational_qc(qc_path)
        expected = {
            "passed": "QC_PASSED",
            "failed": "QC_FAILED",
            "blocked_pending_thresholds": "QC_BLOCKED_PENDING_THRESHOLDS",
            "not_evaluable": "QC_NOT_EVALUABLE",
        }[verified["result"]["overall_status"]]
        observed_status = store.state(attempt)["status"]
        if observed_status not in {expected, "ACCEPTED"}:
            registry.transition(
                attempt,
                expected,
                qc_publication_ref=str(qc_path),
                qc_overall_status=verified["result"]["overall_status"],
            )
        return {
            **verified,
            "verification_status": verified.get("status"),
            "status": "complete",
            "reused": True,
        }
    state = store.state(attempt)
    if state["status"] not in {"SD_ATTACHED", "QC_RUNNING"}:
        return {
            "status": "awaiting_operational_qc",
            "reason": "Exact SD attachment/finalization evidence is not ready",
            "run_id": identity["run_id"],
            "attempt_id": identity["attempt_id"],
        }
    if state["status"] != "QC_RUNNING":
        registry.transition(attempt, "QC_RUNNING")
    frozen = (
        manifest["operational_metadata"].get("purpose_snapshot", {})
        .get("operational_authorities")
    )
    slot = manifest["operational_metadata"]["allocation_snapshot"]
    frozen_present = frozen is not None
    try:
        records = _validate_attempt_authorities(frozen)
    except MainRunOperationalQCError as exc:
        # A snapshot that is present but fails validation (bad digest,
        # tampered/malformed content, a genuinely wrong schema) is a real
        # provenance defect for a MAIN_EXPERIMENT attempt, never something
        # to downgrade into a silent not-evaluable/null-digest result --
        # let it propagate. Only a genuinely-absent snapshot (frozen is
        # None -- older data written before this snapshot machinery
        # existed) is still treated as not evaluable.
        if frozen_present:
            raise
        evidence = _not_evaluable_evidence(manifest, f"{type(exc).__name__}: {exc}")
        records = {}
    else:
        try:
            evidence = derive_main_operational_qc_evidence(attempt)
        except EVIDENCE_ERRORS as exc:
            evidence = _not_evaluable_evidence(manifest, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            # Review finding Q-06: a software fault is not a fact about the Run. Nothing is
            # published, the attempt stays QC_RUNNING, and the QC is tried again.
            return _record_software_fault(attempt, identity, exc)
    published = publish_main_run_operational_qc(
        evidence=evidence,
        expected_slot=slot,
        data_root=data_root,
        threshold_authority=records.get("operational_qc_thresholds"),
        phantom_impedance_authority=records.get("phantom_contact_policy"),
        impedance_method_authority=records.get("impedance_measurement_method"),
        phantom_policy_approval=records.get("phantom_contact_policy_approval"),
        impedance_method_approval=records.get("impedance_method_approval"),
        attempt_authorities=records or None,
    )
    return {
        **published,
        "verification_status": published.get("status"),
        "status": "complete",
        "reused": False,
    }


def auto_publish_main_experiment_operational_qc(
    attach_status: dict,
    *,
    data_root: str | Path,
    attempt_registry=None,
) -> dict:
    """Invoke the attempt-bound transaction.

    Main QC reads only the authorities frozen into the attempt; no live/global policy input is
    accepted (review finding Q-14: two such parameters were accepted and then deleted).
    """

    manifest_path = Path(str(attach_status.get("run_manifest") or ""))
    if not manifest_path.is_file():
        return {"status": "awaiting_operational_qc", "reason": "Run manifest is unavailable"}
    return finalize_main_operational_qc(
        manifest_path.parent,
        data_root=data_root,
        attempt_registry=attempt_registry,
    )


def reconcile_main_operational_qc(
    *, data_root: str | Path, attempt_registry=None
) -> list[dict]:
    """Recover SD-attached/QC-running attempts after a process restart."""

    registry = attempt_registry or AttemptRegistry(data_root)
    results = []
    main_root = Path(data_root) / "experiment1" / "main"
    for number in range(1, 25):
        run_root = main_root / f"run_{number:03d}"
        for attempt in sorted(run_root.glob("attempt_*")) if run_root.is_dir() else ():
            if not (attempt / "run_manifest.json").is_file() or (attempt / "qc.json").is_file():
                continue
            try:
                state = registry.provenance.state(attempt)
                if state["status"] in {"SD_ATTACHED", "QC_RUNNING"}:
                    if _software_fault_backoff_active(attempt):
                        results.append({
                            "status": "error",
                            "reason_code": SOFTWARE_FAULT_REASON_CODE,
                            "attempt_dir": str(attempt),
                            "reason": (
                                "The last quality check hit a software fault; it is tried again on "
                                "a Main status read at least "
                                f"{int(SOFTWARE_FAULT_RETRY_AFTER_S // 60)} minutes after it "
                                f"(reason code: {SOFTWARE_FAULT_REASON_CODE})"
                            ),
                            "retryable": True,
                        })
                        continue
                    results.append(finalize_main_operational_qc(
                        attempt, data_root=data_root, attempt_registry=registry
                    ))
            except Exception as exc:
                results.append({
                    "status": "error",
                    "attempt_dir": str(attempt),
                    "reason": f"{type(exc).__name__}: {exc}",
                })
    return results


def auto_publish_finalized_run_outputs(
    attach_status: dict,
    *,
    data_root: str | Path,
    attempt_registry=None,
) -> dict:
    """Purpose-dispatch automatic publication without crossing firewalls."""

    if attach_status.get("format") == "simple_manifest":
        if attach_status.get("scientific_purpose") == "MAIN_EXPERIMENT":
            return auto_publish_main_experiment_operational_qc(
                attach_status,
                data_root=data_root,
                attempt_registry=attempt_registry,
            )
        return {
            "status": "awaiting_operational_qc",
            "format": "simple_manifest",
            "scientific_purpose": attach_status.get("scientific_purpose"),
            "run_id": attach_status.get("run_id"),
            "attempt_id": attach_status.get("attempt_id"),
            "run_manifest": attach_status.get("run_manifest"),
            "reason": (
                "Raw SD import completed; ordinary purpose-owned QC must evaluate "
                "the exact Run manifest and checksums."
            ),
        }
    return {
        "status": "skipped",
        "reason": "unsupported_attachment_format",
    }


def auto_publish_finalized_dropzone_result(
    result: dict,
    *,
    data_root: str | Path,
    attempt_registry=None,
) -> dict:
    """Augment successful attachments using the purpose-owned dispatcher."""

    publications = []
    for item in result.get("files", []):
        attach = item.get("attach_status") or {}
        if item.get("action") != "attached" or not attach:
            continue
        try:
            publication = auto_publish_finalized_run_outputs(
                attach,
                data_root=data_root,
                attempt_registry=attempt_registry,
            )
        except Exception as exc:
            publication = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
        item["automatic_extraction"] = publication
        publications.append({"run_id": item.get("selected_run_id"), **publication})
    result["automatic_extractions"] = publications
    return result


__all__ = [
    "auto_publish_finalized_dropzone_result",
    "auto_publish_finalized_run_outputs",
    "auto_publish_main_experiment_operational_qc",
    "d96_flagged_channel_masks",
    "derive_main_operational_qc_evidence",
    "finalize_main_operational_qc",
    "read_software_faults",
    "reconcile_main_operational_qc",
]
