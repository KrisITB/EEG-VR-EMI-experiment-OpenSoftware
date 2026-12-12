"""Marker-timing QC helpers: filter-isolation guard validation and the
per-interval timing QC level/summary calculations.

Split out of the former single-file ``eeg/protocol_execution.py`` (move-only,
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from eeg.contracts.timing import (
    FILTER_ISOLATION_CONTEXT_S,
    FILTER_ISOLATION_GUARD_SCHEMA,
)

from eeg.protocol_execution.shared import (
    ProtocolExecutionError,
    TIMING_QC_DURATION_CRITICAL_MS,
    TIMING_QC_DURATION_WARNING_MS,
    TIMING_QC_SCHEMA,
    TIMING_QC_SEQUENCE_WARNING_MS,
    TIMING_QC_SETTLING_CRITICAL_FRACTION,
    TIMING_QC_SETTLING_WARNING_FRACTION,
    _optional_float,
)


def validate_filter_isolation_guard(evidence: dict) -> dict:
    """Fail closed unless explicit host-clock evidence proves the full guard."""

    if not isinstance(evidence, dict) or evidence.get("schema_version") != FILTER_ISOLATION_GUARD_SCHEMA:
        raise ProtocolExecutionError("Filter-isolation guard evidence schema is invalid")
    try:
        start = float(evidence["guard_start_host_monotonic_s"])
        end = float(evidence["guard_end_host_monotonic_s"])
        duration = float(evidence["duration_s"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolExecutionError("Filter-isolation guard timing evidence is invalid") from exc
    observed = end - start
    if (
        not math.isfinite(start)
        or not math.isfinite(end)
        or not math.isfinite(duration)
        or abs(duration - observed) > 1e-9
        or duration < FILTER_ISOLATION_CONTEXT_S
    ):
        raise ProtocolExecutionError("Filter-isolation guard is shorter than 1.500 s")
    if evidence.get("same_refresh_preserved") is not True:
        raise ProtocolExecutionError("Filter-isolation guard did not preserve the same refresh")
    if evidence.get("pure_white_preserved") is not True or evidence.get("visual_state") != "WHITE":
        raise ProtocolExecutionError("Filter-isolation guard did not preserve pure WHITE")
    if int(evidence.get("invalidating_transition_count", -1)) != 0:
        raise ProtocolExecutionError("Filter-isolation guard contains an invalidating transition")
    if not isinstance(evidence.get("refresh_hz"), (int, float)):
        raise ProtocolExecutionError("Filter-isolation guard refresh identity is absent")
    return dict(evidence)


SETTLING_INTERVAL_TYPE = "refresh_stabilization"
FIXED_LEVEL_INTERVAL_TYPES = ("stimulus_epoch", "filter_isolation_guard")
#: Purposes whose Runs always carry an attempt-frozen approved settling duration
#: (run_manager for Main, the start service for technical validation).
_SIGNED_SETTLING_PURPOSES = frozenset({"MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"})
_APPROVED_SOURCE = "plan.design.approved_refresh_stabilization_s"
_COMPARISON = "abs(duration_error_ms) strictly greater than the threshold"


@dataclass(frozen=True)
class TimingQcLevels:
    """The timing QC levels one Run is rated against.

    Stimulus-epoch and filter-isolation-guard intervals use fixed ms levels. A
    refresh-stabilization (settling) interval is WARN above 50 % and CRITICAL above
    80 % of the Run's approved settling duration, read from the Run's own design
    (the attempt-frozen signed value). A Main or technical-validation Run
    without a valid approved duration is refused (fail closed). A Run of any other
    purpose has no signed settling duration: its settling intervals use the fixed
    levels, and the recorded levels say so and why.
    """

    approved_refresh_stabilization_s: Optional[float]
    settling_basis: str
    settling_reason: Optional[str] = None
    interval_warning_ms: float = TIMING_QC_DURATION_WARNING_MS
    interval_critical_ms: float = TIMING_QC_DURATION_CRITICAL_MS
    sequence_warning_ms: float = TIMING_QC_SEQUENCE_WARNING_MS
    settling_warning_fraction: float = TIMING_QC_SETTLING_WARNING_FRACTION
    settling_critical_fraction: float = TIMING_QC_SETTLING_CRITICAL_FRACTION

    @classmethod
    def fixed(cls, reason: str) -> "TimingQcLevels":
        """Fixed levels for every interval type, with the recorded reason."""

        return cls(
            approved_refresh_stabilization_s=None,
            settling_basis="fixed_ms_no_approved_settling_duration",
            settling_reason=reason,
        )

    @classmethod
    def from_design(cls, design: Optional[Mapping[str, Any]]) -> "TimingQcLevels":
        """Build the levels from a Run's design; never from live configuration."""

        design = design if isinstance(design, Mapping) else {}
        purpose = str(design.get("scientific_purpose") or "").upper()
        signed_run = (
            purpose in _SIGNED_SETTLING_PURPOSES
            or bool(design.get("main_refresh_adherence_enabled"))
        )
        raw = design.get("approved_refresh_stabilization_s")
        if raw is None:
            if signed_run:
                raise ProtocolExecutionError(
                    "timing_qc_approved_settling_absent: this Main or technical-validation Run "
                    "has no approved headset settling time, so its settling timing limits "
                    "cannot be set and the Run stops. Check that the headset response check "
                    "in Preparation is signed and current, then start the Run again."
                )
            return cls.fixed(
                "This Run has no approved settling duration (purpose: "
                f"{purpose or 'none'}). Settling intervals are rated against the approved "
                "duration, which only Main and technical-validation Runs carry; this Run's "
                "settling intervals use the fixed epoch/guard levels."
            )
        approved = None
        if not isinstance(raw, bool):
            try:
                approved = float(raw)
            except (TypeError, ValueError):
                approved = None
        if approved is None or not math.isfinite(approved) or approved <= 0.0:
            raise ProtocolExecutionError(
                "timing_qc_approved_settling_invalid: the Run's approved refresh settling "
                f"duration is not a positive finite number of seconds ({raw!r})"
            )
        return cls(
            approved_refresh_stabilization_s=approved,
            settling_basis="fraction_of_approved_settling_duration",
        )

    def thresholds_for(self, interval_type: Optional[str]) -> tuple[float, float]:
        """(WARN, CRITICAL) thresholds in ms for one interval type."""

        if interval_type == SETTLING_INTERVAL_TYPE:
            if self.approved_refresh_stabilization_s is None:
                return (float(self.interval_warning_ms), float(self.interval_critical_ms))
            approved_ms = float(self.approved_refresh_stabilization_s) * 1000.0
            return (
                round(approved_ms * float(self.settling_warning_fraction), 6),
                round(approved_ms * float(self.settling_critical_fraction), 6),
            )
        if interval_type in FIXED_LEVEL_INTERVAL_TYPES:
            return (float(self.interval_warning_ms), float(self.interval_critical_ms))
        raise ProtocolExecutionError(
            f"timing_qc_interval_type_unknown: no timing QC level is defined for {interval_type!r}"
        )

    def level(
        self,
        interval_type: Optional[str],
        duration_error_ms: float,
        *,
        cumulative_sequence_error_ms: float = 0.0,
    ) -> str:
        """PASS / WARN / CRITICAL for one interval (strictly-greater comparisons)."""

        warning_ms, critical_ms = self.thresholds_for(interval_type)
        duration_error = abs(float(duration_error_ms))
        if duration_error > critical_ms:
            level = "CRITICAL"
        elif duration_error > warning_ms:
            level = "WARN"
        else:
            level = "PASS"
        # The cumulative sequence check is unchanged by and applies to every interval.
        if abs(float(cumulative_sequence_error_ms)) > float(self.sequence_warning_ms):
            level = _max_qc_level(level, "WARN")
        return level

    def to_dict(self) -> dict:
        """The levels as recorded in a Run's timing summary (schema v2)."""

        fixed = {
            "basis": "fixed_ms",
            "warning_threshold_ms": float(self.interval_warning_ms),
            "critical_threshold_ms": float(self.interval_critical_ms),
        }
        warning_ms, critical_ms = self.thresholds_for(SETTLING_INTERVAL_TYPE)
        settling = {
            "basis": self.settling_basis,
            "warning_fraction": (
                float(self.settling_warning_fraction)
                if self.approved_refresh_stabilization_s is not None else None
            ),
            "critical_fraction": (
                float(self.settling_critical_fraction)
                if self.approved_refresh_stabilization_s is not None else None
            ),
            "approved_refresh_stabilization_s": self.approved_refresh_stabilization_s,
            "approved_refresh_stabilization_source": (
                _APPROVED_SOURCE if self.approved_refresh_stabilization_s is not None else None
            ),
            "warning_threshold_ms": warning_ms,
            "critical_threshold_ms": critical_ms,
            "reason": self.settling_reason,
        }
        return {
            "decision": "D-122",
            "comparison": _COMPARISON,
            "stimulus_epoch": dict(fixed),
            "filter_isolation_guard": dict(fixed),
            SETTLING_INTERVAL_TYPE: settling,
            "sequence_warning_threshold_ms": float(self.sequence_warning_ms),
        }


_UNTYPED_FIXED_LEVELS = TimingQcLevels.fixed("untyped call: epoch/guard levels")


def timing_qc_level(
    duration_error_ms: float,
    *,
    cumulative_sequence_error_ms: float = 0.0,
    interval_type: Optional[str] = None,
    levels: Optional[TimingQcLevels] = None,
) -> str:
    """
    Determines the quality control (QC) level of one interval.

    Parameters
    ----------
    duration_error_ms: float
        The duration error of the interval in milliseconds.
    cumulative_sequence_error_ms: float, optional
        The cumulative timing error across the sequence in milliseconds, by default 0.0.
    interval_type: str | None, optional
        The interval's type. ``None`` is an epoch/guard call (fixed 30 / 100 ms levels).
    levels: TimingQcLevels | None, optional
        The Run's levels. A settling interval must be rated with them: without them
        the call fails closed rather than fall back to the fixed levels.

    Returns
    -------
    str
        The determined QC level: 'PASS', 'WARN', or 'CRITICAL'.
    """
    if levels is None:
        if interval_type == SETTLING_INTERVAL_TYPE:
            raise ProtocolExecutionError(
                "timing_qc_levels_absent: a refresh-stabilization interval is rated against "
                "the Run's approved settling duration; no levels were given"
            )
        levels = _UNTYPED_FIXED_LEVELS
    return levels.level(
        interval_type if interval_type is not None else "stimulus_epoch",
        duration_error_ms,
        cumulative_sequence_error_ms=cumulative_sequence_error_ms,
    )


def recorded_timing_qc_levels(value: Any) -> dict:
    """Read the levels a timing summary on disk recorded (stage isolation, CLAUDE.md §1).

    ``value`` is a timing summary (``manifest["timing_qc"]``) or a ``timing_qc.json``
    document. Only what the summary itself recorded is returned: an older summary
    (``h1_timing_qc_v1`` or no schema) is reported as pre-schema and its levels are
    never filled in from the current code or configuration.
    """

    if not isinstance(value, Mapping) or not value:
        return {"status": "absent", "schema": None, "levels": None}
    summary = value.get("summary") if isinstance(value.get("summary"), Mapping) else value
    schema = summary.get("schema") or value.get("schema")
    if schema == TIMING_QC_SCHEMA:
        levels = summary.get("levels")
        if isinstance(levels, Mapping):
            return {"status": "recorded", "schema": schema, "levels": dict(levels)}
        return {"status": "not_initialised", "schema": schema, "levels": None}
    warning = _optional_float(summary.get("duration_warning_threshold_ms"))
    critical = _optional_float(summary.get("duration_critical_threshold_ms"))
    single = (
        {"warning": warning, "critical": critical}
        if warning is not None and critical is not None else None
    )
    return {
        "status": "pre_schema",
        "schema": schema,
        "levels": None,
        "recorded_single_level_ms": single,
        "note": (
            "This timing record is older and does not list levels per interval type; "
            "it recorded at most one level pair for every interval type. Its levels are "
            "not filled in from the current configuration."
        ),
    }


def build_timing_qc_summary(
    rows: list[dict],
    *,
    planned_duration_s: Optional[float] = None,
    current_interval: Optional[dict] = None,
    levels: Optional[TimingQcLevels] = None,
) -> dict:
    """
    Builds a summary of the timing QC status based on individual interval rows.

    Parameters
    ----------
    rows : list[dict]
        A list of timing records for individual intervals.
    planned_duration_s : float | None, optional
        The planned sequence duration in seconds, by default None.
    current_interval : dict | None, optional
        Data for the currently active interval, by default None.
    levels : TimingQcLevels | None, optional
        The Run's levels, recorded in the summary (``None`` before a plan is set).

    Returns
    -------
    dict
        A dictionary summarizing the timing quality across all completed intervals.
    """
    worst = None
    worst_abs = 0.0
    
    # Iterate through all timing rows to find the one with the worst error
    for row in rows:
        error = _optional_float(row.get("duration_error_ms")) or 0.0
        abs_error = abs(error)
        if worst is None or abs_error > worst_abs:
            worst = row
            worst_abs = abs_error

    row_levels = [str(row.get("qc_level") or "PASS").upper() for row in rows]
    # The cumulative error of the last row gives the total sequence error
    cumulative = (_optional_float(rows[-1].get("cumulative_sequence_error_ms")) or 0.0) if rows else 0.0
    sequence_level = "WARN" if abs(cumulative) > TIMING_QC_SEQUENCE_WARNING_MS else "PASS"
    overall = sequence_level
    
    # The overall QC level is the maximum of all individual block levels and the sequence level
    for level in row_levels:
        overall = _max_qc_level(overall, level)

    summary = {
        "schema": TIMING_QC_SCHEMA,
        "status": overall,
        "overall_qc_level": overall,
        "sequence_qc_level": sequence_level,
        "levels": levels.to_dict() if levels is not None else None,
        "sequence_warning_threshold_ms": TIMING_QC_SEQUENCE_WARNING_MS,
        "interval_count": len(rows),
        "pass_count": sum(1 for level in row_levels if level == "PASS"),
        "warning_count": sum(1 for level in row_levels if level == "WARN"),
        "critical_count": sum(1 for level in row_levels if level == "CRITICAL"),
        "worst_interval_abs_duration_error_ms": round(worst_abs, 3),
        "worst_interval_duration_error_ms": round(float(worst.get("duration_error_ms") or 0.0), 3) if worst else 0.0,
        "worst_interval": _compact_timing_interval(worst),
        "cumulative_timed_sequence_error_ms": round(cumulative, 3),
        "planned_timed_sequence_duration_s": round(float(planned_duration_s), 6) if planned_duration_s is not None else None,
        "current_interval": current_interval,
    }
    return summary


def _max_qc_level(left: str, right: str) -> str:
    """
    Returns the maximum of two QC levels.

    Parameters
    ----------
    left : str
        The first QC level ('PASS', 'WARN', 'CRITICAL').
    right : str
        The second QC level ('PASS', 'WARN', 'CRITICAL').

    Returns
    -------
    str
        The more severe QC level between the two.
    """
    ranks = {"PASS": 0, "WARN": 1, "WARNING": 1, "CRITICAL": 2}
    left_level = str(left or "PASS").upper()
    right_level = str(right or "PASS").upper()
    # Return the one with the highest severity rank
    return left_level if ranks.get(left_level, 0) >= ranks.get(right_level, 0) else ("WARN" if right_level == "WARNING" else right_level)


def _compact_timing_interval(row: Optional[dict]) -> Optional[dict]:
    """
    Reduces an interval dictionary to only its essential timing fields.

    Parameters
    ----------
    row : dict | None
        The original interval data row.

    Returns
    -------
    dict | None
        A compacted version of the interval data, or None if the input was not a dict.
    """
    if not isinstance(row, dict):
        return None
    keys = (
        "interval_type",
        "sequence_index",
        "boundary_index",
        "condition_id",
        "rate_hz",
        "duration_error_ms",
        "start_lateness_ms",
        "end_lateness_ms",
        "cumulative_sequence_error_ms",
        "qc_level",
    )
    # Extract only the listed keys if they exist in the row
    return {key: row.get(key) for key in keys if row.get(key) is not None}

