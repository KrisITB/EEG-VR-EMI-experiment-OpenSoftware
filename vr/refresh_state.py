"""Versioned Quest refresh manipulation-adherence verification state.

The shared mechanics deliberately separate requested, synthetic physical,
observed, and verified refresh rates. Policies state whether results are
technical/nonformal evidence or Main operational QC; neither is independent
optical evidence of panel emission.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional

from eeg.contracts.scientific_design import REFRESH_RATES_HZ


REFRESH_RESULT_SCHEMA_VERSION = "quest_refresh_result.v1"
REFRESH_STATE_SCHEMA_VERSION = "quest_refresh_state.v1"
REFRESH_EVIDENCE_SCHEMA_VERSION = "quest_refresh_evidence.v1"


class RefreshVerificationStatus(str, Enum):
    UNVERIFIED = "unverified"
    REQUESTING = "requesting"
    COLLECTING = "collecting"
    VERIFIED = "verified"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INCONCLUSIVE = "inconclusive"
    INVALID = "invalid"
    TIMED_OUT = "timed_out"


class RefreshRequestOutcome(str, Enum):
    FULFILLED = "fulfilled"
    REJECTED = "rejected"
    TIMED_OUT = "timed_out"
    UNSUPPORTED = "unsupported"
    NOT_SETTLED = "not_settled"


class RetainedAdherenceStatus(str, Enum):
    NOT_STARTED = "not_started"
    ACTIVE = "active"
    ADHERENT = "adherent"
    FAILED = "failed"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class QuestRefreshPolicy:
    name: str
    version: str
    thresholds: dict[str, Any]
    hardware_interface_status: str = "provisional"
    formal_acquisition_allowed: bool = False
    permits_verified_result: bool = True
    evidence_scope: str = "technical_validation"
    independent_optical_measurement: bool = False
    scientific_endpoint_authority: bool = False
    hardware_approval_authority: bool = False
    requires_external_main_readiness: bool = False

    def __post_init__(self) -> None:
        if self.hardware_interface_status not in {
            "synthetic_only", "provisional", "descriptive_only",
            "manipulation_adherence_qc",
        }:
            raise ValueError("unknown Quest refresh evidence interface status")
        if self.independent_optical_measurement or self.scientific_endpoint_authority:
            raise ValueError("Quest refresh evidence cannot become optical or endpoint authority")
        if self.hardware_approval_authority:
            raise ValueError("Quest refresh evidence cannot approve hardware")
        if self.formal_acquisition_allowed and not (
            self.evidence_scope == "main_experiment_operational_qc"
            and self.hardware_interface_status == "manipulation_adherence_qc"
            and self.requires_external_main_readiness
        ):
            raise ValueError("formal use requires the explicit externally-approved Main QC policy")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_COMMON_THRESHOLDS: dict[str, Any] = {
    "supported_rates_hz": list(REFRESH_RATES_HZ),
    "nominal_tolerance_hz": 0.5,
    "callback_rate_tolerance_fraction": 0.02,
    "integer_multiple_absolute_tolerance_seconds": 0.001,
    "integer_multiple_relative_tolerance_fraction": 0.10,
    "changed_minimum_valid_intervals": 120,
    "same_rate_minimum_valid_intervals": 90,
    "changed_minimum_evidence_duration_seconds": 2.0,
    "same_rate_minimum_evidence_duration_seconds": 1.5,
    "minimum_valid_fraction": 0.98,
    "allowed_isolated_missed_frames": 1,
    "repeated_miss_window_seconds": 2.0,
    "long_gap_minimum_frame_multiple": 3,
    "callback_stoppage_seconds": 1.0,
    "evidence_freshness_seconds": 2.0,
    "maximum_timestamps_per_chunk": 256,
    "maximum_pending_chunks": 32,
    "maximum_pending_bytes": 1_048_576,
    "flush_interval_seconds": 0.25,
    "finalization_timeout_seconds": 5.0,
    "sustained_shift_minimum_intervals": 8,
    "maximum_consecutive_failed_epochs": 2,
    "maximum_total_failed_epochs": 3,
    "abort_on_first_failure": False,
    "allow_reverification_at_next_boundary": True,
    "escalation_enabled": True,
    "invalidation_level": "affected_epoch",
    "emulator_changed_boundary_seconds": 5.5,
    "emulator_same_boundary_seconds": 4.5,
    "real_changed_boundary_seconds": 10.0,
    "real_same_boundary_seconds": 8.0,
    "emulator_screenshot_allowance_seconds": 0.25,
    "real_screenshot_allowance_seconds": 0.75,
    "screenshot_safety_margin_seconds": 0.25,
}


def policy_profile(name: str) -> QuestRefreshPolicy:
    normalized = str(name or "").strip().lower()
    if normalized == "synthetic_test_strict":
        return QuestRefreshPolicy(
            name=normalized,
            version="phase6b.synthetic_test_strict.v1",
            thresholds=dict(_COMMON_THRESHOLDS),
            hardware_interface_status="synthetic_only",
            permits_verified_result=True,
        )
    if normalized == "technical_pilot_provisional":
        thresholds = dict(_COMMON_THRESHOLDS)
        thresholds["escalation_enabled"] = False
        return QuestRefreshPolicy(
            name=normalized,
            version="phase6b.technical_pilot_provisional.v1",
            thresholds=thresholds,
            hardware_interface_status="provisional",
            permits_verified_result=True,
        )
    if normalized == "descriptive_only":
        thresholds = dict(_COMMON_THRESHOLDS)
        thresholds["escalation_enabled"] = False
        return QuestRefreshPolicy(
            name=normalized,
            version="phase6b.descriptive_only.v1",
            thresholds=thresholds,
            hardware_interface_status="descriptive_only",
            permits_verified_result=False,
        )
    if normalized == "experiment1_main_refresh_adherence":
        return QuestRefreshPolicy(
            name=normalized,
            version="experiment1_main_refresh_adherence.v1",
            thresholds=dict(_COMMON_THRESHOLDS),
            hardware_interface_status="manipulation_adherence_qc",
            formal_acquisition_allowed=True,
            permits_verified_result=True,
            evidence_scope="main_experiment_operational_qc",
            independent_optical_measurement=False,
            scientific_endpoint_authority=False,
            hardware_approval_authority=False,
            requires_external_main_readiness=True,
        )
    raise ValueError(f"Unknown Quest refresh policy profile: {name}")


@dataclass
class CallbackIntervalSummary:
    callback_count: Optional[int] = None
    valid_callback_count: Optional[int] = None
    valid_callback_fraction: Optional[float] = None
    callback_interval_q05_seconds: Optional[float] = None
    callback_interval_q25_seconds: Optional[float] = None
    callback_interval_median_seconds: Optional[float] = None
    callback_interval_q75_seconds: Optional[float] = None
    callback_interval_q95_seconds: Optional[float] = None
    maximum_callback_interval_seconds: Optional[float] = None
    observed_callback_delivery_rate_hz: Optional[float] = None
    inferred_base_cadence_hz: Optional[float] = None
    effective_callback_rate_hz: Optional[float] = None
    median_absolute_interval_deviation_seconds: Optional[float] = None
    missed_frame_count: Optional[int] = None
    doubled_interval_count: Optional[int] = None
    long_gap_count: Optional[int] = None
    invalid_interval_count: Optional[int] = None
    rate_segment_count: Optional[int] = None
    evidence_duration_seconds: Optional[float] = None
    continuity_valid: bool = True
    invalidation_reasons: list[str] = field(default_factory=list)
    # D-166: (t_last - t_first) / (N - 1) over the window, and 1 / that (Hz).
    mean_frame_interval_seconds: Optional[float] = None
    mean_frame_rate_hz: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: pm256 (F): the contracted measured-rate fields, flat on every result file.
DECLARED_RATE_RESULT_FIELDS: tuple[str, ...] = (
    "measured_rate_hz_headset_clock",
    "measured_rate_hz_board_clock_converted",
    "declared_rate_hz",
    "declared_rates_digest",
    "declared_rates_status",
    "rate_deviation_hz",
    "rate_limit_hz",
)


@dataclass
class QuestRefreshResult:
    policy: QuestRefreshPolicy
    run_id: Optional[str] = None
    condition_id: Optional[str] = None
    sequence_index: Optional[int] = None
    condition_event_id: Optional[int] = None
    selection_revision: int = 0
    refresh_revision: int = 0
    request_id: Optional[str] = None
    browser_session_id: Optional[str] = None
    requested_target_rate_hz: Optional[int] = None
    synthetic_active_rate_hz: Optional[int] = None
    request_started_at: Optional[str] = None
    request_outcome: Optional[str] = None
    request_fulfilled_at: Optional[str] = None
    #: a request_result that arrives after the first one (the page's promise
    #: settling late) is kept here; it never overwrites the first record above.
    request_outcome_late: Optional[str] = None
    request_fulfilled_at_late: Optional[str] = None
    request_result_arrived_late: bool = False
    pre_request_nominal_rate_hz: Optional[float] = None
    pre_request_nominal_observed_at: Optional[str] = None
    observed_nominal_rate_hz: Optional[float] = None
    nominal_rate_observed_at: Optional[str] = None
    adb_configured_rate_hz: Optional[float] = None
    adb_active_mode_hz: Optional[float] = None
    adb_mode_observed_at: Optional[str] = None
    #: seconds from the start of the ADB re-read to the end of the read
    #: that first matched the target (None when no read matched within the
    #: limit), how many reads were taken, and the full re-read record.
    adb_active_mode_time_to_match_s: Optional[float] = None
    adb_active_mode_read_count: Optional[int] = None
    adb_active_mode_reread: Optional[dict[str, Any]] = None
    callback_interval_summary: Optional[CallbackIntervalSummary] = None
    #: the frames the missed-frame count is taken from (the frames after
    #: the headset's confirmation of the new rate, or the whole window on the
    #: same-rate path), with that count. ``callback_interval_summary``
    #: and the top-level ``missed_frame_count`` keep the whole window.
    missed_frame_window: Optional[dict[str, Any]] = None
    frameratechange_events: list[dict[str, Any]] = field(default_factory=list)
    document_visible: Optional[bool] = None
    immersive_session_active: Optional[bool] = None
    xr_callbacks_active: Optional[bool] = None
    scene_visual_state: Optional[str] = None
    display_active: Optional[bool] = None
    headset_wake_state: Optional[str] = None
    browser_visible_vr: Optional[bool] = None
    brightness_percent: Optional[int] = None
    brightness_verified_at_start: Optional[bool] = None
    continuous_brightness_observable: Optional[bool] = None
    passive_brightness_observations: list[dict[str, Any]] = field(default_factory=list)
    verified_active_rate_hz: Optional[float] = None
    verification_status: str = RefreshVerificationStatus.UNVERIFIED.value
    verification_completed_at: Optional[str] = None
    retained_started_at: Optional[str] = None
    retained_ended_at: Optional[str] = None
    retained_adherence_status: str = RetainedAdherenceStatus.NOT_STARTED.value
    first_failure_time: Optional[str] = None
    last_valid_time: Optional[str] = None
    ever_verified: bool = False
    recovered: bool = False
    reverification_required: bool = False
    invalidation_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: reasons from evidence that arrived after the verdict was made; kept
    #: for audit, never part of the decided result's invalidation_reasons.
    post_decision_diagnostics: list[str] = field(default_factory=list)
    threshold_status: dict[str, Any] = field(default_factory=dict)
    evidence_provenance: list[dict[str, Any]] = field(default_factory=list)
    operator_summary: str = "Unverified — NONFORMAL / PROVISIONAL"
    screenshot: Optional[dict[str, Any]] = None
    marker_linkage: Optional[dict[str, Any]] = None
    #: pm256 (F): what the headset achieved in this window, measured from its own
    #: page-frame timestamps after the confirmation, against the declared rate
    #: (``vr.declared_rate_check.window_measurement``). Record only: the Run-level
    #: refusal judges the Run mean at Run stop, never this one window.
    declared_rate_measurement: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        measurement = self.declared_rate_measurement or {}
        for name in DECLARED_RATE_RESULT_FIELDS:
            payload[name] = measurement.get(name)
        payload["schema_version"] = REFRESH_RESULT_SCHEMA_VERSION
        payload["policy_name"] = self.policy.name
        payload["policy_version"] = self.policy.version
        payload["policy_thresholds"] = dict(self.policy.thresholds)
        payload["hardware_interface_status"] = self.policy.hardware_interface_status
        payload["formal_acquisition_allowed"] = self.policy.formal_acquisition_allowed
        payload["evidence_scope"] = self.policy.evidence_scope
        payload["independent_optical_measurement"] = self.policy.independent_optical_measurement
        payload["scientific_endpoint_authority"] = self.policy.scientific_endpoint_authority
        payload["hardware_approval_authority"] = self.policy.hardware_approval_authority
        payload["requires_external_main_readiness"] = self.policy.requires_external_main_readiness
        payload.pop("policy", None)
        payload["run_identity"] = {"run_id": self.run_id}
        payload["condition_identity"] = {
            "condition_id": self.condition_id,
            "sequence_index": self.sequence_index,
            "condition_event_id": self.condition_event_id,
        }
        summary = self.callback_interval_summary
        payload.update({
            "observed_callback_delivery_rate_hz": summary.observed_callback_delivery_rate_hz if summary else None,
            "inferred_base_cadence_hz": summary.inferred_base_cadence_hz if summary else None,
            # Deprecated compatibility projection. Never allow this payload
            # alias to diverge from the explicit inferred-base result.
            "effective_callback_rate_hz": summary.inferred_base_cadence_hz if summary else None,
            "callback_count": summary.callback_count if summary else None,
            "valid_callback_count": summary.valid_callback_count if summary else None,
            "valid_callback_fraction": summary.valid_callback_fraction if summary else None,
            "callback_interval_quantiles_seconds": ({
                "q05": summary.callback_interval_q05_seconds,
                "q25": summary.callback_interval_q25_seconds,
                "median": summary.callback_interval_median_seconds,
                "q75": summary.callback_interval_q75_seconds,
                "q95": summary.callback_interval_q95_seconds,
            } if summary else None),
            "maximum_callback_interval_seconds": summary.maximum_callback_interval_seconds if summary else None,
            "median_absolute_interval_deviation_seconds": summary.median_absolute_interval_deviation_seconds if summary else None,
            "missed_frame_count": summary.missed_frame_count if summary else None,
            "doubled_interval_count": summary.doubled_interval_count if summary else None,
            "long_gap_count": summary.long_gap_count if summary else None,
            "invalid_interval_count": summary.invalid_interval_count if summary else None,
            "rate_segment_count": summary.rate_segment_count if summary else None,
            "visual_state": self.scene_visual_state,
        })
        # Compatibility is explicit and retains its historical requested-factor meaning.
        payload["refresh_rate_hz"] = self.requested_target_rate_hz
        payload["legacy_field_semantics"] = {
            "refresh_rate_hz": "requested_experimental_condition_not_verified",
            "effective_callback_rate_hz": "deprecated_compatibility_only_non_authoritative_equivalent_to_inferred_base_cadence_hz",
        }
        return payload


__all__ = [
    "REFRESH_EVIDENCE_SCHEMA_VERSION",
    "REFRESH_RESULT_SCHEMA_VERSION",
    "REFRESH_STATE_SCHEMA_VERSION",
    "CallbackIntervalSummary",
    "QuestRefreshPolicy",
    "QuestRefreshResult",
    "RefreshRequestOutcome",
    "RefreshVerificationStatus",
    "RetainedAdherenceStatus",
    "policy_profile",
]
