"""one shared check of whether a Run can be extracted and counted.

(operator, "q01 - a") "Fail early: run the analysis
checks as part of the quality check, before acceptance, so a bad Run gets its
pair re-recorded the normal way."

Before the checks below ran only after a Run had been accepted (in the
extraction, and the floor only when the analysis loaded its inputs), where
no route re-records the pair. They now live here, in ONE place, and are used by
both the extraction (``eeg.extraction.ordinary``) and Main QC
(``eeg.operational_qc.automation``), so the two cannot drift apart and Main QC
judges the very slices the extraction will cut (for the same placement settings:
Main QC uses the defaults, host send times and latency allowance 0 ms)

* the placement refusals (no usable marker send time for an
  epoch, the start-row sign check, the live-lag check);
* the refusals that follow from the placed slices (a slice or the filtered
  span outside the fitted unbroken stretch, the same-rate guard, the continuous
  span);
* the window check (two or more consecutive corrupt card rows) and the
   floor (no condition may lose more than 1 of its 24 card windows).

No threshold, rule or number is new here. ``prepare_run_slices`` is the code
that used to sit inline in the extraction; it raises ``ExtractionError`` exactly
as before. ``assess_run_feasibility`` is the same call with the refusal returned
as a record instead of raised, plus the floor, for Main QC.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from eeg.contracts.timing import FILTER_ISOLATION_CONTEXT_S, FILTER_ISOLATION_GUARD_SCHEMA

from .contracts import DEFAULT_LATENCY_ALLOWANCE_MS, DEFAULT_PLACEMENT_BASIS, ExtractionError
from .host_placement import (
    COMPARISON_LATENCY_ALLOWANCES_MS,
    PLACEMENT_BASIS_HOST,
    PLACEMENT_BASIS_LEGACY,
    PLACEMENT_POLICY_ID,
    SEND_TIMES_MISSING_ERROR,
    UNPLACEABLE_ERROR,
    board_model,
    c3_live_report,
    c3_report,
    guard_consequence,
    live_lag_table,
    load_send_attempts,
    match_attempts,
    placement_constants,
    placement_sensitivity,
    sd_markers_and_breaks,
    select_live_host,
    select_sd_host,
    unplaceable_epochs,
)
from .live_selection import select_live
from .sd_corrupt_rows import epoch_sd_evaluability
from .sd_epoch_floor import count_sd_epoch_floor
from .sd_selection import select_sd
from .slice_policy import SD_SLICE_OUTSIDE_STRETCH_ERROR, enforce_condition_guard

FEASIBILITY_SCHEMA = "main_run_extraction_feasibility.v1"
#: Reason code of the floor at Main QC (the analysis keeps its own code for the same count).
SD_EPOCH_FLOOR_NOT_MET = "sd_epoch_floor_not_met"

_NEXT_CHANGE_SOURCE = (
    "protocol_runtime.json filter_isolation_guard_completed.guard_end_host_monotonic_s, "
    "mapped to the LSL clock with the offset at that epoch's CONDITION_END"
)


@dataclass(frozen=True)
class PreparedRunSlices:
    """The 96 placed slices of one Run and what the extraction needs to cut them."""

    live_selections: list[dict]
    sd_selections: list[dict]
    host_placement_block: dict
    guard_spares: list[tuple[dict, dict]]
    live_span: tuple[int, int]
    sd_span: tuple[int, int]
    live_span_times: np.ndarray
    #: per epoch, in epoch order: ``sd_evaluability``, ``corrupt_rows_in_slice``, ``longest_consecutive_run``.
    sd_evaluability: list[dict]


def require_sd_stretch_selection(phase4b: dict) -> None:
    """refuse when the SD anchors span more than one unbroken stretch."""

    selection = phase4b.get("sd_stretch_selection") or {}
    if selection.get("status") == "failed":
        raise ExtractionError(
            selection.get("error") or "sd_stretch_span",
            selection.get("reason") or "SD anchors span more than one unbroken stretch",
            details={
                "onset_anchors_per_stretch": selection.get("onset_anchors_per_stretch"),
                "stretch_count": selection.get("stretch_count"),
                "stretches_with_anchors": selection.get("stretches_with_anchors"),
            },
        )


def validate_filter_isolation_guard(evidence: dict) -> dict:
    try:
        start = float(evidence["guard_start_host_monotonic_s"])
        end = float(evidence["guard_end_host_monotonic_s"])
        duration = float(evidence["duration_s"])
        refresh = float(evidence["refresh_hz"])
        invalidating = int(evidence["invalidating_transition_count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ExtractionError("filter_isolation_guard_invalid", "Filter-isolation guard timing/state evidence is invalid") from exc
    if (
        evidence.get("schema_version") != FILTER_ISOLATION_GUARD_SCHEMA
        or not all(math.isfinite(value) for value in (start, end, duration, refresh))
        or abs(duration - (end - start)) > 1e-9
        or duration < FILTER_ISOLATION_CONTEXT_S
        or evidence.get("same_refresh_preserved") is not True
        or evidence.get("pure_white_preserved") is not True
        or evidence.get("visual_state") != "WHITE"
        or invalidating != 0
    ):
        raise ExtractionError("filter_isolation_guard_invalid", "Filter-isolation guard evidence does not prove the required 1.500-second same-refresh pure-WHITE state")
    return dict(evidence)


def filter_isolation_guards(protocol_runtime: dict) -> list[dict]:
    guards = [
        validate_filter_isolation_guard(dict(row.get("payload") or {}))
        for row in protocol_runtime.get("events", [])
        if row.get("type") == "filter_isolation_guard_completed"
    ]
    if (
        len(guards) != 96
        or [int(row.get("sequence_index", -1)) for row in guards]
        != list(range(96))
    ):
        raise ExtractionError(
            "filter_isolation_guard_incomplete",
            "Current extraction requires one validated post-epoch guard for every retained epoch",
        )
    return guards


def attach_next_change_times(boundaries: list[dict], guards: list[dict]) -> None:
    """Place each epoch's recorded guard end on the LSL clock (the next-change time).

    The guard ends when the host's next refresh or screen change may begin. The
    offset between the monotonic and LSL clocks is taken at the same epoch's
    CONDITION_END (about 1.5 s earlier), so drift between them is negligible.
    """

    by_sequence = {int(row["sequence_index"]): row for row in guards}
    for boundary in boundaries:
        guard = by_sequence.get(int(boundary["sequence_index"]))
        end_mono = boundary.get("end_host_monotonic_s")
        if guard is None or end_mono is None or boundary.get("end_time") is None:
            continue
        offset = float(boundary["end_time"]) - float(end_mono)
        boundary["next_change_time"] = float(guard["guard_end_host_monotonic_s"]) + offset
        boundary["next_change_source"] = _NEXT_CHANGE_SOURCE


def continuous_span(selections: list[dict], sample_rate_hz: int, source_length: int) -> tuple[int, int]:
    if len(selections) != 96 or any(int(row["count"]) <= 0 for row in selections):
        raise ExtractionError("continuous_span_unavailable", "Every retained epoch must be extractable before constructing a continuous span")
    context = int(math.ceil(FILTER_ISOLATION_CONTEXT_S * sample_rate_hz))
    start = int(selections[0]["start"]) - context
    end = int(selections[-1]["end"]) + context
    if start < 0 or end > source_length:
        raise ExtractionError("continuous_context_unavailable", "The source does not contain the required first/final filter context")
    return start, end


def require_span_inside_fit_stretch(span: tuple[int, int], fit_stretch: dict | None) -> None:
    """the filtered SD span (slices plus filter context) stays in the fit stretch.

    A stop/start whose restarted counter reads as continuous leaves no
    ``discontinuity_id``, so the stretch bounds are the only guard.
    """

    if not fit_stretch:
        return
    first, end = int(fit_stretch["first_row"]), int(fit_stretch["end_row"])
    if first <= span[0] and span[1] <= end:
        return
    raise ExtractionError(
        SD_SLICE_OUTSIDE_STRETCH_ERROR,
        (
            f"The SD filtered span rows [{span[0]}, {span[1]}) (slices plus filter "
            f"context) leave the fitted unbroken stretch [{first}, {end}) (D-76)"
        ),
        details={
            "sd_span": [span[0], span[1]],
            "fit_stretch_bounds": [first, end],
            "scope": "filtered_span_with_context",
        },
    )


def validate_continuous_source_map(source_map: np.ndarray, start: int, end: int) -> None:
    selected = source_map[start:end]
    if len(selected) != end - start or not len(selected):
        raise ExtractionError("continuous_span_discontinuity", "Continuous source-map bounds are invalid")
    persisted = np.asarray(selected["persisted_row_index"], dtype=np.int64)
    if not np.array_equal(persisted, np.arange(persisted[0], persisted[0] + len(selected))):
        raise ExtractionError("continuous_span_discontinuity", "Continuous source rows contain a gap or duplicate")
    if "discontinuity_id" in selected.dtype.names and np.any(selected["discontinuity_id"] != -1):
        raise ExtractionError("continuous_span_discontinuity", "A recording discontinuity lies inside the scientific span")


def prepare_run_slices(
    *,
    placement_basis: str,
    latency_allowance_ms: float,
    fit: dict,
    boundaries: list[dict],
    filter_guards: list[dict],
    live,
    sd,
    semantic_path: Path,
    observations_path: Path,
    sd_path: Path,
    sd_source_kind: str,
) -> PreparedRunSlices:
    """Place the 96 slices of one Run and apply every refusal that follows from the placement.

    Raises ``ExtractionError`` with the established codes. ``boundaries`` gain their
    ``next_change_time`` (as before). Nothing is written.
    """

    host_placement_block: dict
    if placement_basis == PLACEMENT_BASIS_HOST:
        attempts = load_send_attempts(semantic_path)
        if not attempts:
            raise ExtractionError(
                SEND_TIMES_MISSING_ERROR,
                "The semantic-marker evidence records no marker-byte send times, so the slices cannot be placed on the computer's clock (D-98)",
            )
        if not Path(observations_path).is_file():
            raise ExtractionError(
                SEND_TIMES_MISSING_ERROR,
                "The Wireless marker observations are absent, so the live slices cannot be placed on the computer's clock (D-98)",
            )
        card_markers, card_breaks = sd_markers_and_breaks(sd_path, source_kind=sd_source_kind)
        model = board_model(match_attempts(attempts, card_markers, card_breaks), stretch=fit.get("fit_stretch"), attempts=attempts)
        lag_table = live_lag_table(attempts, observations_path)
        lags = {key: value["lag_s"] for key, value in lag_table.items()}
        latency_ms = float(latency_allowance_ms)
        live_selections = [
            select_live_host(live, boundary, lags, model["rate_hz"], latency_ms=latency_ms, attempts=attempts)
            for boundary in boundaries
        ]
        sd_selections = [select_sd_host(len(sd.values), boundary, fit, model, latency_ms=latency_ms) for boundary in boundaries]
        c3 = c3_report(sd_selections, boundaries)
        c3_live = c3_live_report(live_selections, boundaries)
        unplaceable = unplaceable_epochs(sd_selections, live_selections, boundaries)
        if unplaceable:
            raise ExtractionError(
                UNPLACEABLE_ERROR,
                f"{len(unplaceable)} epoch(s) cannot be placed on the computer's clock from the marker send times "
                f"(sequence indices {[item['sequence_index'] for item in unplaceable]}); first: {unplaceable[0]['reasons']} (D-98)",
                details={"epochs": unplaceable},
            )
        host_placement_block = {
            "policy": PLACEMENT_POLICY_ID,
            "basis": PLACEMENT_BASIS_HOST,
            "latency_allowance_ms": latency_ms,
            "latency_allowance_status": "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)",
            "pause_rule_status": "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)",
            "pause_handling": "unchanged: each slice is exactly 2,500 SD / 1,250 live rows from its start; a hidden pause inside it lengthens it (D-115)",
            "placement_constants": placement_constants(),
            "board_rate_hz_vs_host": model["rate_hz"],
            "anchor_attempts_used": len(model["attempts"]),
            "c3": c3,
            "c3_live": c3_live,
            "live_lags": [
                {"sequence_index": row["sequence_index"], "anchor_attempt": row["anchor_attempt"], "lag_s": row["lag_s"],
                 **{k: v for k, v in (lag_table.get(("CONDITION_ONSET", row["sequence_index"], row["anchor_attempt"])) or {}).items() if k != "lag_s"}}
                for row in c3_live["epochs"]
            ],
            "comparison_allowances_ms": list(COMPARISON_LATENCY_ALLOWANCES_MS),
            "comparison_start_rows": placement_sensitivity(
                boundaries, fit, model, live, lags, attempts, row_count=len(sd.values),
                allowances_ms=COMPARISON_LATENCY_ALLOWANCES_MS,
            ),
        }
    elif placement_basis == PLACEMENT_BASIS_LEGACY:
        live_selections = [select_live(live, boundary) for boundary in boundaries]
        sd_selections = [select_sd(len(sd.values), boundary, fit) for boundary in boundaries]
        host_placement_block = {
            "policy": PLACEMENT_POLICY_ID, "basis": PLACEMENT_BASIS_LEGACY,
            "note": "pre-D-98 placement on the live stream's clock; explicit opt-out, not for scientific use",
        }
    else:
        raise ExtractionError("unsupported_placement_basis", f"Unknown slice placement basis: {placement_basis!r}")
    outside = [
        (boundary["sequence_index"], selection)
        for boundary, selection in zip(boundaries, sd_selections, strict=True)
        if selection["status"] == "outside_fit_stretch"
    ]
    if outside:
        sequence, selection = outside[0]
        raise ExtractionError(
            SD_SLICE_OUTSIDE_STRETCH_ERROR,
            (
                f"{len(outside)} SD slice(s) leave the fitted unbroken stretch; first: sequence "
                f"{sequence} rows {selection['attempted_bounds']} vs stretch "
                f"{selection['fit_stretch_bounds']} (D-76)"
            ),
            details={"sequence_indices": [item[0] for item in outside]},
        )
    attach_next_change_times(boundaries, filter_guards)
    guard_spares: list[tuple[dict, dict]] = []
    for boundary, live_selection, sd_selection in zip(boundaries, live_selections, sd_selections, strict=True):
        guard_spares.append((
            enforce_condition_guard(boundary, live_selection, source="live") or {},
            enforce_condition_guard(boundary, sd_selection, source="sd") or {},
        ))
    if placement_basis == PLACEMENT_BASIS_HOST:
        # what the recorded losses do to the guard spare (record only; no start or guard changes).
        host_placement_block["guard_consequence"] = guard_consequence(
            host_placement_block["c3"], host_placement_block["c3_live"], guard_spares
        )
    live_span = continuous_span(live_selections, 125, len(live.values))
    sd_span = continuous_span(sd_selections, 250, len(sd.values))
    require_span_inside_fit_stretch(sd_span, fit.get("fit_stretch"))
    validate_continuous_source_map(live.source_map, *live_span)
    validate_continuous_source_map(sd.source_map, *sd_span)
    live_span_times = np.asarray(live.timestamps[live_span[0]:live_span[1]], dtype="<f8")
    if len(live_span_times) != live_span[1] - live_span[0] or np.any(np.diff(live_span_times) <= 0):
        raise ExtractionError("continuous_span_discontinuity", "Wireless timestamps are not strictly continuous and increasing")
    # two or more consecutive corrupt card rows make the epoch not evaluable on SD.
    # Every slice is placed here (``continuous_span`` above refuses a Run with an unplaced one),
    # so no slice is given an "evaluable" verdict without its rows being read.
    sd_evaluability = [
        epoch_sd_evaluability(int(selection["start"]), int(selection["end"]), sd.sd_flagged_rows)
        for selection in sd_selections
    ]
    return PreparedRunSlices(
        live_selections=live_selections,
        sd_selections=sd_selections,
        host_placement_block=host_placement_block,
        guard_spares=guard_spares,
        live_span=live_span,
        sd_span=sd_span,
        live_span_times=live_span_times,
        sd_evaluability=sd_evaluability,
    )


def sd_epoch_floor_of(prepared: PreparedRunSlices, boundaries: list[dict]) -> dict:
    """The floor counted on the placed slices (the same count the analysis applies)."""

    return count_sd_epoch_floor([
        {
            "sequence_index": int(boundary["sequence_index"]),
            "condition_hz": int(boundary["condition_hz"]),
            "sd": {"sd_evaluability": evaluability["sd_evaluability"]},
        }
        for boundary, evaluability in zip(boundaries, prepared.sd_evaluability, strict=True)
    ])


def _plain(value):
    """Refusal details as plain JSON (no numpy scalars, no tuples)."""

    return json.loads(json.dumps(value, default=lambda item: item.item() if hasattr(item, "item") else str(item)))


def assess_run_feasibility(
    *,
    phase4b: dict,
    protocol_runtime: dict,
    fit: dict,
    boundaries: list[dict],
    live,
    sd,
    semantic_path: Path,
    observations_path: Path,
    sd_path: Path,
    sd_source_kind: str,
    placement_basis: str = DEFAULT_PLACEMENT_BASIS,
    latency_allowance_ms: float = DEFAULT_LATENCY_ALLOWANCE_MS,
) -> tuple[dict, PreparedRunSlices | None]:
    """Would the extraction and the floor take this Run? (for Main QC.)

    Returns the feasibility record and, when the Run is extractable, the placed
    slices (the extraction's own selections). An ``ExtractionError`` becomes the
    record's ``refusal``; any other error is a software fault and propagates.
    """

    record = {
        "schema_version": FEASIBILITY_SCHEMA,
        "placement": {
            "policy": PLACEMENT_POLICY_ID,
            "basis": placement_basis,
            "latency_allowance_ms": float(latency_allowance_ms),
        },
        "extractable": False,
        "refusal": None,
        "sd_epoch_floor": None,
        "feasible": False,
    }
    try:
        require_sd_stretch_selection(phase4b)
        prepared = prepare_run_slices(
            placement_basis=placement_basis,
            latency_allowance_ms=latency_allowance_ms,
            fit=fit,
            boundaries=boundaries,
            filter_guards=filter_isolation_guards(protocol_runtime),
            live=live,
            sd=sd,
            semantic_path=semantic_path,
            observations_path=observations_path,
            sd_path=sd_path,
            sd_source_kind=sd_source_kind,
        )
    except ExtractionError as exc:
        record["refusal"] = {
            "reason_code": str(exc.code),
            "message": str(exc),
            "details": _plain(exc.details),
        }
        return record, None
    floor = sd_epoch_floor_of(prepared, boundaries)
    record["extractable"] = True
    record["sd_epoch_floor"] = floor
    record["feasible"] = bool(floor["run_counts"])
    return record, prepared


__all__ = [
    "FEASIBILITY_SCHEMA",
    "PreparedRunSlices",
    "SD_EPOCH_FLOOR_NOT_MET",
    "assess_run_feasibility",
    "attach_next_change_times",
    "continuous_span",
    "filter_isolation_guards",
    "prepare_run_slices",
    "require_sd_stretch_selection",
    "require_span_inside_fit_stretch",
    "sd_epoch_floor_of",
    "validate_continuous_source_map",
    "validate_filter_isolation_guard",
]
