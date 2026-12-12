"""Deterministic Run-level affine alignment of normalized semantic events."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

import numpy as np

from emulators.experiment1 import EXPERIMENT1_HARDWARE_INTERFACE_STATUS
from emulators.run_signature_matching import HostRunMarkerManifest
from emulators.semantic_event_normalization import (
    START_DELIMITER_ANCHOR_POLICY,
    ConflictStatus,
    DuplicateStatus,
    NormalizedDecodeDiagnostic,
    NormalizedDecodedEvent,
    SourcePath,
)
from emulators.semantic_marker_codec import (
    DecodeDiagnosticKind,
    FrameType,
    SEMANTIC_MARKER_PROTOCOL_VERSION,
)


ALIGNMENT_SCHEMA_VERSION = "experiment1_sd_host_affine_alignment_v1"
NOMINAL_SD_SAMPLE_RATE_HZ = 250.0


class AlignmentStatus(str, Enum):
    INVALID = "invalid"
    FIT_ONLY = "fit_only"
    LIMITED_QC = "limited_qc"
    QC_EVALUABLE = "qc_evaluable"
    QC_PASS = "qc_pass"
    QC_FAIL = "qc_fail"


class ThresholdStatus(str, Enum):
    NOT_EVALUABLE = "not_evaluable"
    UNCONFIGURED = "unconfigured_provisional"
    PROVISIONAL_PASS = "provisional_pass"
    PROVISIONAL_FAIL = "provisional_fail"


class RoundingPolicy(str, Enum):
    NEAREST = "nearest_ties_to_even"
    FLOOR = "floor"
    CEILING = "ceiling"


@dataclass(frozen=True)
class AlignmentThresholds:
    """Explicit provisional diagnostic thresholds; every default is disabled."""

    median_absolute_residual_seconds: float | None = None
    maximum_absolute_residual_seconds: float | None = None
    outlier_absolute_residual_seconds: float | None = None
    outlier_robust_sigma_multiplier: float | None = None
    maximum_outlier_count: int | None = None
    hardware_validated: bool = False

    def __post_init__(self) -> None:
        for value, label in (
            (
                self.median_absolute_residual_seconds,
                "median_absolute_residual_seconds",
            ),
            (
                self.maximum_absolute_residual_seconds,
                "maximum_absolute_residual_seconds",
            ),
            (
                self.outlier_absolute_residual_seconds,
                "outlier_absolute_residual_seconds",
            ),
            (
                self.outlier_robust_sigma_multiplier,
                "outlier_robust_sigma_multiplier",
            ),
        ):
            if value is not None and (not math.isfinite(float(value)) or value < 0):
                raise ValueError(f"{label} must be finite and nonnegative")
        if self.maximum_outlier_count is not None and self.maximum_outlier_count < 0:
            raise ValueError("maximum_outlier_count must be nonnegative")
        if self.hardware_validated:
            raise ValueError("Phase 4B thresholds cannot be hardware-validated")

    @property
    def qc_thresholds_configured(self) -> bool:
        return any(
            value is not None
            for value in (
                self.median_absolute_residual_seconds,
                self.maximum_absolute_residual_seconds,
                self.maximum_outlier_count,
            )
        )


@dataclass(frozen=True)
class AffineFitResult:
    observed_intercept_seconds: float
    host_seconds_per_sd_sample: float
    effective_sd_samples_per_host_second: float
    estimated_clock_drift_ppm: float
    event_ids: tuple[int, ...]
    sd_sample_indices: tuple[int, ...]
    host_observation_times: tuple[float, ...]
    residuals_seconds: tuple[float, ...]
    residual_degrees_of_freedom: int
    excluded_event_ids: tuple[int, ...] = ()
    exclusion_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "observed_intercept_seconds": self.observed_intercept_seconds,
            "host_seconds_per_sd_sample": self.host_seconds_per_sd_sample,
            "effective_sd_samples_per_host_second": self.effective_sd_samples_per_host_second,
            "estimated_clock_drift_ppm": self.estimated_clock_drift_ppm,
            "event_ids": list(self.event_ids),
            "sd_sample_indices": list(self.sd_sample_indices),
            "host_observation_times": list(self.host_observation_times),
            "residuals_seconds": list(self.residuals_seconds),
            "residual_degrees_of_freedom": self.residual_degrees_of_freedom,
            "excluded_event_ids": list(self.excluded_event_ids),
            "exclusion_reasons": list(self.exclusion_reasons),
        }


@dataclass(frozen=True)
class AlignmentQCResult:
    alignment_status: AlignmentStatus
    protocol_version: int
    run_identity: str
    run_complete: bool
    host_clock_domain: str | None
    anchor_policy: str
    matched_event_count: int
    distinct_sd_index_count: int
    residual_degrees_of_freedom: int | None
    excluded_event_count: int
    observed_intercept_seconds: float | None
    host_seconds_per_sd_sample: float | None
    effective_sd_samples_per_host_second: float | None
    estimated_clock_drift_ppm: float | None
    residuals_seconds: tuple[float, ...]
    median_absolute_residual_seconds: float | None
    maximum_absolute_residual_seconds: float | None
    missing_sd_event_ids: tuple[int, ...]
    missing_wireless_event_ids: tuple[int, ...]
    duplicate_event_ids: tuple[int, ...]
    conflicting_event_ids: tuple[int, ...]
    ambiguous_event_ids: tuple[int, ...]
    outlier_event_ids: tuple[int, ...]
    failure_reasons: tuple[str, ...]
    hardware_interface_status: str
    threshold_status: ThresholdStatus
    primary_fit: AffineFitResult | None
    sensitivity_fit: AffineFitResult | None
    fit_available: bool
    residual_qc_eligible: bool
    thresholds_configured: bool
    hardware_interface_confirmed: bool
    sensitivity_fit_failure_reason: str | None = None
    fit_sd_index_range: tuple[int, int] | None = None
    fit_excluded_anchors: tuple[dict, ...] = ()
    schema_version: str = ALIGNMENT_SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "alignment_status": self.alignment_status.value,
            "protocol_version": self.protocol_version,
            "run_identity": self.run_identity,
            "run_complete": self.run_complete,
            "host_clock_domain": self.host_clock_domain,
            "anchor_policy": self.anchor_policy,
            "matched_event_count": self.matched_event_count,
            "distinct_sd_index_count": self.distinct_sd_index_count,
            "residual_degrees_of_freedom": self.residual_degrees_of_freedom,
            "excluded_event_count": self.excluded_event_count,
            "observed_intercept_seconds": self.observed_intercept_seconds,
            "host_seconds_per_sd_sample": self.host_seconds_per_sd_sample,
            "effective_sd_samples_per_host_second": self.effective_sd_samples_per_host_second,
            "estimated_clock_drift_ppm": self.estimated_clock_drift_ppm,
            "residuals_seconds": list(self.residuals_seconds),
            "median_absolute_residual_seconds": self.median_absolute_residual_seconds,
            "maximum_absolute_residual_seconds": self.maximum_absolute_residual_seconds,
            "missing_sd_event_ids": list(self.missing_sd_event_ids),
            "missing_wireless_event_ids": list(self.missing_wireless_event_ids),
            "duplicate_event_ids": list(self.duplicate_event_ids),
            "conflicting_event_ids": list(self.conflicting_event_ids),
            "ambiguous_event_ids": list(self.ambiguous_event_ids),
            "outlier_event_ids": list(self.outlier_event_ids),
            "failure_reasons": list(self.failure_reasons),
            "hardware_interface_status": self.hardware_interface_status,
            "threshold_status": self.threshold_status.value,
            "fit_available": self.fit_available,
            "residual_qc_eligible": self.residual_qc_eligible,
            "thresholds_configured": self.thresholds_configured,
            "hardware_interface_confirmed": self.hardware_interface_confirmed,
            "primary_fit": self.primary_fit.to_dict() if self.primary_fit else None,
            "sensitivity_fit": (
                self.sensitivity_fit.to_dict() if self.sensitivity_fit else None
            ),
            "sensitivity_fit_failure_reason": self.sensitivity_fit_failure_reason,
            "fit_sd_index_range": (
                list(self.fit_sd_index_range) if self.fit_sd_index_range else None
            ),
            "fit_excluded_anchors": [dict(item) for item in self.fit_excluded_anchors],
        }


@dataclass(frozen=True)
class _MatchedCoordinate:
    protocol_version: int
    frame_type: FrameType
    semantic_event_id: int
    logical_payload: bytes
    transmission_attempt: int
    sd_sample_index: int
    wireless_packet_index: int
    host_observation_time: float

    @property
    def canonical_key(self) -> tuple:
        return (
            self.protocol_version,
            int(self.frame_type),
            self.semantic_event_id,
            self.logical_payload,
            self.transmission_attempt,
            self.sd_sample_index,
            self.wireless_packet_index,
        )


def _event_position(event: NormalizedDecodedEvent) -> int:
    if event.source_path is SourcePath.SD:
        return int(event.sd_sample_index)
    return int(event.wireless_packet_index)


def _ordered_subsequence(
    events: Iterable[NormalizedDecodedEvent], manifest: HostRunMarkerManifest
) -> bool:
    expected_ids = tuple(manifest.semantic_event_ids)
    expected_positions = {event_id: index for index, event_id in enumerate(expected_ids)}
    expected_types = (
        {
            event_id: frame_type
            for event_id, frame_type in zip(
                expected_ids, manifest.expected_frame_sequence
            )
        }
        if len(manifest.expected_frame_sequence) == len(expected_ids)
        else {}
    )
    logical: dict[tuple[int, int], NormalizedDecodedEvent] = {}
    for event in sorted(events, key=_event_position):
        key = (int(event.frame_type), event.semantic_event_id)
        logical.setdefault(key, event)
    positions: list[int] = []
    for event in logical.values():
        position = expected_positions.get(event.semantic_event_id)
        if position is None:
            return False
        expected_type = expected_types.get(event.semantic_event_id)
        if expected_type is not None and event.frame_type is not expected_type:
            return False
        positions.append(position)
    return positions == sorted(positions) and len(positions) == len(set(positions))


def _fit_coordinates(
    coordinates: Iterable[_MatchedCoordinate],
    *,
    excluded_event_ids: tuple[int, ...] = (),
    exclusion_reasons: tuple[str, ...] = (),
) -> AffineFitResult | None:
    values = tuple(sorted(coordinates, key=lambda value: value.canonical_key))
    if len(values) < 2:
        return None
    sd = tuple(np.float64(value.sd_sample_index).item() for value in values)
    host = tuple(np.float64(value.host_observation_time).item() for value in values)
    if len(set(sd)) < 2:
        return None
    mean_sd = math.fsum(sd) / len(sd)
    mean_host = math.fsum(host) / len(host)
    centered_sd = tuple(value - mean_sd for value in sd)
    centered_host = tuple(value - mean_host for value in host)
    variance = math.fsum(value * value for value in centered_sd)
    covariance = math.fsum(
        left * right for left, right in zip(centered_sd, centered_host)
    )
    scale = max(1.0, max(abs(value) for value in centered_sd) ** 2 * len(values))
    if not math.isfinite(variance) or variance <= np.finfo(np.float64).eps * scale:
        return None
    slope = covariance / variance
    if not math.isfinite(slope) or slope <= 0.0:
        return None
    intercept = math.fsum((mean_host, -(slope * mean_sd)))
    residuals = tuple(
        math.fsum((timestamp, -intercept, -(slope * sample)))
        for sample, timestamp in zip(sd, host)
    )
    effective_rate = 1.0 / slope
    drift_ppm = (effective_rate / NOMINAL_SD_SAMPLE_RATE_HZ - 1.0) * 1_000_000.0
    return AffineFitResult(
        observed_intercept_seconds=intercept,
        host_seconds_per_sd_sample=slope,
        effective_sd_samples_per_host_second=effective_rate,
        estimated_clock_drift_ppm=drift_ppm,
        event_ids=tuple(value.semantic_event_id for value in values),
        sd_sample_indices=tuple(int(value.sd_sample_index) for value in values),
        host_observation_times=host,
        residuals_seconds=residuals,
        residual_degrees_of_freedom=len(values) - 2,
        excluded_event_ids=excluded_event_ids,
        exclusion_reasons=exclusion_reasons,
    )


def _outlier_ids(
    fit: AffineFitResult, thresholds: AlignmentThresholds
) -> tuple[int, ...]:
    absolute_limit = thresholds.outlier_absolute_residual_seconds
    multiplier = thresholds.outlier_robust_sigma_multiplier
    if absolute_limit is None and multiplier is None:
        return ()
    median_residual = statistics.median(fit.residuals_seconds)
    deviations = tuple(
        abs(value - median_residual) for value in fit.residuals_seconds
    )
    mad = statistics.median(deviations)
    robust_sigma = 1.4826 * mad
    outliers: list[int] = []
    for event_id, deviation in zip(fit.event_ids, deviations):
        exceeds_absolute = absolute_limit is not None and deviation > absolute_limit
        exceeds_robust = (
            multiplier is not None
            and robust_sigma > 0.0
            and deviation > multiplier * robust_sigma
        )
        if exceeds_absolute or exceeds_robust:
            outliers.append(event_id)
    return tuple(sorted(set(outliers)))


def _threshold_status(
    *,
    fit: AffineFitResult,
    thresholds: AlignmentThresholds,
    outlier_ids: tuple[int, ...],
) -> ThresholdStatus:
    if len(fit.event_ids) < 4:
        return ThresholdStatus.NOT_EVALUABLE
    if not thresholds.qc_thresholds_configured:
        return ThresholdStatus.UNCONFIGURED
    median_absolute = statistics.median(abs(value) for value in fit.residuals_seconds)
    maximum_absolute = max(abs(value) for value in fit.residuals_seconds)
    failed = any(
        (
            limit is not None and measured > limit
            for measured, limit in (
                (median_absolute, thresholds.median_absolute_residual_seconds),
                (maximum_absolute, thresholds.maximum_absolute_residual_seconds),
                (len(outlier_ids), thresholds.maximum_outlier_count),
            )
        )
    )
    return (
        ThresholdStatus.PROVISIONAL_FAIL
        if failed
        else ThresholdStatus.PROVISIONAL_PASS
    )


def _excluded_diagnostic_count(diagnostics: Iterable) -> int:
    """Diagnostics that stand for a frame actually excluded from alignment.

    A recovered short frame was kept (not excluded), so it is not counted; and
    a dropped-marker-bytes diagnostic at the same marker offset as another
    counted diagnostic describes the same lost bytes, so it is counted once.
    """

    offsets = {
        diagnostic.marker_offset
        for diagnostic in diagnostics
        if diagnostic.kind is not DecodeDiagnosticKind.SHORT_FRAME_RECOVERED
    }
    return len(offsets)


def align_normalized_events(
    events: Iterable[NormalizedDecodedEvent],
    manifest: HostRunMarkerManifest,
    *,
    thresholds: AlignmentThresholds | None = None,
    enable_sensitivity_fit: bool = False,
    normalization_diagnostics: Iterable[NormalizedDecodeDiagnostic] = (),
    fit_sd_index_range: tuple[int, int] | None = None,
    fit_range_reason: str = "SD sample index outside the fit range",
) -> AlignmentQCResult:
    """Validate, deduplicate, match, and fit one Run of normalized v2 events.

    ``fit_sd_index_range`` (half-open SD row ordinals) restricts the affine fit
    to anchors inside one unbroken card stretch. Validation, ordering
    and Run completeness still use every event; anchors outside the range are
    left out of the fit and listed in ``fit_excluded_anchors`` with
    ``fit_range_reason``. The fit-quality thresholds are unchanged.
    """

    if not isinstance(manifest, HostRunMarkerManifest):
        raise TypeError("manifest must be a HostRunMarkerManifest")
    thresholds = thresholds or AlignmentThresholds()
    values = tuple(events)
    decode_diagnostics = tuple(normalization_diagnostics)
    failures: list[str] = []
    expected_protocol = int(manifest.protocol_version)
    if expected_protocol != SEMANTIC_MARKER_PROTOCOL_VERSION or any(
        event.protocol_version != expected_protocol for event in values
    ):
        failures.append("Phase 4B alignment requires one compatible protocol v2 stream.")
    if any(event.anchor_policy != START_DELIMITER_ANCHOR_POLICY for event in values):
        failures.append("Mixed or unsupported semantic-event anchor policy.")

    valid = tuple(
        event
        for event in values
        if event.checksum_valid
        and event.protocol_version == expected_protocol
        and event.anchor_policy == START_DELIMITER_ANCHOR_POLICY
    )
    invalid_checksum_ids = {
        event.semantic_event_id for event in values if not event.checksum_valid
    }
    incompatible_protocol_ids = {
        event.semantic_event_id
        for event in values
        if event.protocol_version != expected_protocol
    }
    invalid_anchor_ids = {
        event.semantic_event_id
        for event in values
        if event.anchor_policy != START_DELIMITER_ANCHOR_POLICY
    }
    wireless = tuple(event for event in valid if event.source_path is SourcePath.WIRELESS)
    domains = {str(event.host_clock_domain).strip() for event in wireless if event.host_clock_domain}
    if wireless and any(not event.host_clock_domain for event in wireless):
        failures.append("Every wireless event requires an explicit host clock domain.")
    if len(domains) != 1:
        failures.append("Exactly one host clock domain is required per Run; mixed clock domains are invalid.")
    host_clock_domain = next(iter(domains)) if len(domains) == 1 else None
    if any(
        event.host_observation_time is None
        or not math.isfinite(float(event.host_observation_time))
        for event in wireless
    ):
        failures.append("Wireless host observations must be finite timestamps.")

    tag = manifest.compact_run_tag
    if any(
        event.frame_type in (FrameType.RUN_START, FrameType.RUN_END)
        and event.logical_payload != tag
        for event in valid
    ):
        failures.append("A run boundary payload conflicts with the host Run identity.")

    base_groups: dict[tuple[int, int, int], list[NormalizedDecodedEvent]] = {}
    for event in valid:
        base_groups.setdefault(event.identity_key, []).append(event)
    conflicting_ids: set[int] = set()
    duplicate_ids: set[int] = set()
    ambiguous_ids: set[int] = set()
    missing_sd_ids: set[int] = set()
    missing_wireless_ids: set[int] = set()
    matched: list[_MatchedCoordinate] = []

    for key in sorted(base_groups):
        candidates = base_groups[key]
        payloads = {event.logical_payload for event in candidates}
        if len(payloads) > 1 or any(
            event.conflict_status is ConflictStatus.HARD_CONFLICT
            for event in candidates
        ):
            conflicting_ids.add(key[2])
            continue
        sd_candidates = sorted(
            (event for event in candidates if event.source_path is SourcePath.SD),
            key=lambda event: (event.transmission_attempt, _event_position(event)),
        )
        wireless_candidates = sorted(
            (event for event in candidates if event.source_path is SourcePath.WIRELESS),
            key=lambda event: (event.transmission_attempt, _event_position(event)),
        )
        if (
            len(sd_candidates) > 1
            or len(wireless_candidates) > 1
            or any(
                event.duplicate_status is DuplicateStatus.IDENTICAL_DUPLICATE
                for event in candidates
            )
        ):
            duplicate_ids.add(key[2])
        if not sd_candidates:
            if wireless_candidates:
                missing_sd_ids.add(key[2])
            continue
        if not wireless_candidates:
            missing_wireless_ids.add(key[2])
            continue
        common_attempts = {
            event.transmission_attempt for event in sd_candidates
        } & {event.transmission_attempt for event in wireless_candidates}
        if not common_attempts:
            ambiguous_ids.add(key[2])
            continue
        attempt = min(common_attempts)
        sd_event = next(
            event for event in sd_candidates if event.transmission_attempt == attempt
        )
        wireless_event = next(
            event
            for event in wireless_candidates
            if event.transmission_attempt == attempt
        )
        if wireless_event.host_observation_time is None:
            continue
        matched.append(
            _MatchedCoordinate(
                protocol_version=key[0],
                frame_type=FrameType(key[1]),
                semantic_event_id=key[2],
                logical_payload=sd_event.logical_payload,
                transmission_attempt=attempt,
                sd_sample_index=int(sd_event.sd_sample_index),
                wireless_packet_index=int(wireless_event.wireless_packet_index),
                host_observation_time=float(wireless_event.host_observation_time),
            )
        )

    for source in (SourcePath.SD, SourcePath.WIRELESS):
        source_events = tuple(
            event
            for event in valid
            if event.source_path is source
            and event.semantic_event_id not in conflicting_ids
        )
        if source_events and not _ordered_subsequence(source_events, manifest):
            failures.append(f"{source.value} semantic event order contradicts the host manifest.")

    expected_order = {
        event_id: index for index, event_id in enumerate(manifest.semantic_event_ids)
    }
    host_ordered = sorted(
        matched,
        key=lambda value: expected_order.get(value.semantic_event_id, len(expected_order)),
    )
    if any(
        right.host_observation_time < left.host_observation_time
        for left, right in zip(host_ordered, host_ordered[1:])
    ):
        failures.append("Host observations are nonmonotonic relative to validated semantic order.")

    sd_valid = tuple(
        event
        for event in valid
        if event.source_path is SourcePath.SD
        and event.semantic_event_id not in conflicting_ids
    )
    run_complete = any(
        event.frame_type is FrameType.RUN_START and event.logical_payload == tag
        for event in sd_valid
    ) and any(
        event.frame_type is FrameType.RUN_END and event.logical_payload == tag
        for event in sd_valid
    )

    matched = sorted(matched, key=lambda value: value.canonical_key)
    fit_excluded: list[dict] = []
    if fit_sd_index_range is not None:
        low, high = (int(value) for value in fit_sd_index_range)
        inside = [value for value in matched if low <= value.sd_sample_index < high]
        fit_excluded = [
            {
                "semantic_event_id": value.semantic_event_id,
                "frame_type": value.frame_type.name,
                "sd_sample_index": value.sd_sample_index,
                "host_observation_time": value.host_observation_time,
                "reason": fit_range_reason,
            }
            for value in matched
            if not low <= value.sd_sample_index < high
        ]
        matched = inside
    distinct_indices = len({value.sd_sample_index for value in matched})
    fatal_validation = bool(failures)
    primary = None if fatal_validation else _fit_coordinates(matched)
    if not fatal_validation and (len(matched) < 2 or distinct_indices < 2):
        failures.append("At least two matched events at distinct SD indices are required for a fit.")
    elif not fatal_validation and primary is None:
        failures.append("SD-index variance is zero or numerically degenerate.")

    outlier_ids: tuple[int, ...] = ()
    sensitivity = None
    sensitivity_failure = None
    threshold_status = ThresholdStatus.NOT_EVALUABLE
    if primary is not None:
        outlier_ids = _outlier_ids(primary, thresholds)
        threshold_status = _threshold_status(
            fit=primary, thresholds=thresholds, outlier_ids=outlier_ids
        )
        if enable_sensitivity_fit and outlier_ids:
            remaining = tuple(
                value
                for value in matched
                if value.semantic_event_id not in set(outlier_ids)
            )
            if len(remaining) >= 3 and len({value.sd_sample_index for value in remaining}) >= 3:
                sensitivity = _fit_coordinates(
                    remaining,
                    excluded_event_ids=outlier_ids,
                    exclusion_reasons=tuple(
                        f"semantic event {event_id} diagnosed as a primary-fit outlier"
                        for event_id in outlier_ids
                    ),
                )
            else:
                sensitivity_failure = (
                    "Sensitivity fit requires at least three remaining events at three distinct SD indices."
                )

    if primary is None:
        status = AlignmentStatus.INVALID
    elif len(matched) == 2:
        status = AlignmentStatus.FIT_ONLY
    elif len(matched) == 3:
        status = AlignmentStatus.LIMITED_QC
    elif threshold_status is ThresholdStatus.PROVISIONAL_PASS:
        status = AlignmentStatus.QC_PASS
    elif threshold_status is ThresholdStatus.PROVISIONAL_FAIL:
        status = AlignmentStatus.QC_FAIL
    else:
        status = AlignmentStatus.QC_EVALUABLE

    residuals = primary.residuals_seconds if primary else ()
    excluded_ids = (
        invalid_checksum_ids
        | incompatible_protocol_ids
        | invalid_anchor_ids
        | conflicting_ids
        | ambiguous_ids
        | missing_sd_ids
        | missing_wireless_ids
    )
    return AlignmentQCResult(
        alignment_status=status,
        protocol_version=expected_protocol,
        run_identity=manifest.canonical_run_id,
        run_complete=run_complete,
        host_clock_domain=host_clock_domain,
        anchor_policy=START_DELIMITER_ANCHOR_POLICY,
        matched_event_count=len(matched),
        distinct_sd_index_count=distinct_indices,
        residual_degrees_of_freedom=(
            primary.residual_degrees_of_freedom if primary else None
        ),
        excluded_event_count=len(excluded_ids) + _excluded_diagnostic_count(decode_diagnostics),
        observed_intercept_seconds=(
            primary.observed_intercept_seconds if primary else None
        ),
        host_seconds_per_sd_sample=(
            primary.host_seconds_per_sd_sample if primary else None
        ),
        effective_sd_samples_per_host_second=(
            primary.effective_sd_samples_per_host_second if primary else None
        ),
        estimated_clock_drift_ppm=(
            primary.estimated_clock_drift_ppm if primary else None
        ),
        residuals_seconds=residuals,
        median_absolute_residual_seconds=(
            statistics.median(abs(value) for value in residuals) if residuals else None
        ),
        maximum_absolute_residual_seconds=(
            max(abs(value) for value in residuals) if residuals else None
        ),
        missing_sd_event_ids=tuple(sorted(missing_sd_ids)),
        missing_wireless_event_ids=tuple(sorted(missing_wireless_ids)),
        duplicate_event_ids=tuple(sorted(duplicate_ids)),
        conflicting_event_ids=tuple(sorted(conflicting_ids)),
        ambiguous_event_ids=tuple(sorted(ambiguous_ids)),
        outlier_event_ids=outlier_ids,
        failure_reasons=tuple(dict.fromkeys(failures)),
        hardware_interface_status=EXPERIMENT1_HARDWARE_INTERFACE_STATUS,
        threshold_status=threshold_status,
        primary_fit=primary,
        sensitivity_fit=sensitivity,
        fit_available=primary is not None,
        residual_qc_eligible=primary is not None and len(matched) >= 4,
        thresholds_configured=thresholds.qc_thresholds_configured,
        hardware_interface_confirmed=False,
        sensitivity_fit_failure_reason=sensitivity_failure,
        fit_sd_index_range=(
            (int(fit_sd_index_range[0]), int(fit_sd_index_range[1]))
            if fit_sd_index_range is not None
            else None
        ),
        fit_excluded_anchors=tuple(fit_excluded),
    )


def _require_fit(result: AlignmentQCResult) -> AffineFitResult:
    if result.primary_fit is None:
        raise ValueError("Alignment coefficients are unavailable")
    return result.primary_fit


def sd_index_to_host_time(result: AlignmentQCResult, sd_sample_index: float) -> float:
    fit = _require_fit(result)
    value = float(sd_sample_index)
    if not math.isfinite(value):
        raise ValueError("sd_sample_index must be finite")
    return math.fsum((fit.observed_intercept_seconds, fit.host_seconds_per_sd_sample * value))


def host_time_to_sd_index(result: AlignmentQCResult, host_time: float) -> float:
    fit = _require_fit(result)
    value = float(host_time)
    if not math.isfinite(value):
        raise ValueError("host_time must be finite")
    return (value - fit.observed_intercept_seconds) / fit.host_seconds_per_sd_sample


def host_time_to_integer_sd_index(
    result: AlignmentQCResult,
    host_time: float,
    policy: RoundingPolicy,
) -> int:
    value = host_time_to_sd_index(result, host_time)
    selected = RoundingPolicy(policy)
    if selected is RoundingPolicy.NEAREST:
        lower = math.floor(value)
        fraction = value - lower
        half_tolerance = 8.0 * math.ulp(value)
        if abs(fraction - 0.5) <= half_tolerance:
            return lower if lower % 2 == 0 else lower + 1
        return int(round(value))
    if selected is RoundingPolicy.FLOOR:
        return math.floor(value)
    return math.ceil(value)


__all__ = [
    "ALIGNMENT_SCHEMA_VERSION",
    "NOMINAL_SD_SAMPLE_RATE_HZ",
    "AlignmentStatus",
    "ThresholdStatus",
    "RoundingPolicy",
    "AlignmentThresholds",
    "AffineFitResult",
    "AlignmentQCResult",
    "align_normalized_events",
    "sd_index_to_host_time",
    "host_time_to_sd_index",
    "host_time_to_integer_sd_index",
]
