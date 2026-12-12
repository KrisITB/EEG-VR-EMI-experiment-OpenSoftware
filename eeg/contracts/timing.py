"""Observed acquisition timing and retained-boundary contracts only."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum


# 0.75 -> 1.25 -> 1.5 s. 1.25 s was measured (emulator-derived
# hardware confirmation pending). 1.5 s is the operator
# the stated rounding rule applied to the
# measured central band's upper bound (1.3 s), not its point estimate, rounds up to 1.5 s.
# See docs/methods/FILTER_CONTEXT_DERIVATION_2026-09-13.md for the full derivation.
FILTER_ISOLATION_CONTEXT_S = 1.5
# amended (operator) the software holds the same-rate
# white screen this much beyond the 1.5 s guard before any refresh or screen change,
# so a good slice is not failed by milliseconds (covers +-2,000 ppm drift = 20 ms per
# 10 s, plus timer jitter). FILTER_ISOLATION_CONTEXT_S itself is unchanged.
GUARD_HOLD_MARGIN_S = 0.050
FILTER_ISOLATION_GUARD_HOLD_S = FILTER_ISOLATION_CONTEXT_S + GUARD_HOLD_MARGIN_S
FILTER_ISOLATION_GUARD_SCHEMA = "experiment1_filter_isolation_guard.v1"


class TimeStatus(str, Enum):
    OBSERVED = "observed"
    UNAVAILABLE = "unavailable"
    CONFLICTING = "conflicting"


@dataclass(frozen=True)
class RetainedTiming:
    retained_start_host_time: float
    retained_end_host_time: float
    retained_midpoint_host_time: float
    time_reference_host_time: float
    time_clock_domain: str
    time_status: TimeStatus
    schema_version: str = "retained_timing.v1"

    def validate(self) -> None:
        if self.retained_end_host_time <= self.retained_start_host_time:
            raise ValueError("retained host interval must be non-empty")
        expected = (self.retained_start_host_time + self.retained_end_host_time) / 2
        if abs(self.retained_midpoint_host_time - expected) > 1e-9:
            raise ValueError("retained midpoint must be derived from observed boundaries")
        if not self.time_clock_domain:
            raise ValueError("time_clock_domain is required")

    def raw_time_within_run_min(self, first_retained_start_host_time: float) -> float:
        self.validate()
        return (self.retained_midpoint_host_time - first_retained_start_host_time) / 60.0

    def to_dict(self) -> dict:
        self.validate()
        result = asdict(self)
        result["time_status"] = self.time_status.value
        return result


@dataclass(frozen=True)
class RetainedBoundaryAlignment:
    semantic_event_id: str
    semantic_observation_identity: str
    host_start_event_identity: str
    host_end_event_identity: str
    host_clock_domain: str
    mapped_sd_start_float: float | None
    mapped_sd_end_float: float | None
    selected_sd_start_index: int | None
    selected_sd_end_index_exclusive: int | None
    rounding_policy: str
    alignment_schema_version: str
    mapping_fingerprint: str | None
    fit_status: str
    fit_eligibility: str
    residual_diagnostics: dict
    sensitivity_mapping_reference: str | None
    # a slice starts at CONDITION_START and is exactly 2,500 SD / 1,250
    # live samples; CONDITION_END never cuts it (eeg/extraction/slice_policy.py).
    retained_interval_convention: str = "[CONDITION_START,CONDITION_START+2500_SD|1250_live)"
    semantic_role: str = "CONDITION_ONSET_identifies_upcoming_epoch"

    def validate(self) -> None:
        if self.rounding_policy != "ceil_start_fixed_length":
            raise ValueError("primary SD index selection must use ceil start, fixed length (D-76)")
        if self.retained_interval_convention != "[CONDITION_START,CONDITION_START+2500_SD|1250_live)":
            raise ValueError("retained interval must be the D-76 fixed-length half-open slice")
        indices = (self.selected_sd_start_index, self.selected_sd_end_index_exclusive)
        if all(value is not None for value in indices) and indices[1] <= indices[0]:
            raise ValueError("selected SD interval must be non-empty")

    def to_dict(self) -> dict:
        self.validate()
        return asdict(self)
