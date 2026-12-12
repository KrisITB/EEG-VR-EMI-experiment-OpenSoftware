"""Phase 7A1 acquisition-side contracts for Experiment 1.

These contracts describe acquisition truth only.  They deliberately do not
decide extraction eligibility, analysis validity, or report conclusions.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import IntFlag
from typing import Any

from .purpose import AcquisitionPurpose, PURPOSE_POLICIES


SEMANTIC_FRAME_RETRY_POLICY_SCHEMA = "semantic_frame_retry_policy.v1"
HOST_CONDITION_EVENT_SCHEMA = "host_condition_event.v2"
RECORDING_ROW_INDEX_SCHEMA = "recording_row_index.v1"


@dataclass(frozen=True)
class SemanticFrameRetryPolicy:
    max_frame_attempts: int = 2
    byte_retry_allowed: bool = False
    reuse_semantic_event_id: bool = True
    schema_version: str = SEMANTIC_FRAME_RETRY_POLICY_SCHEMA

    def validate(self) -> None:
        if self.max_frame_attempts != 2:
            raise ValueError("semantic marker v2 permits one initial frame and one whole-frame retry")
        if self.byte_retry_allowed:
            raise ValueError("semantic marker v2 never retries individual bytes")
        if not self.reuse_semantic_event_id:
            raise ValueError("a whole-frame retry must reuse its semantic event identity")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


DEFAULT_SEMANTIC_FRAME_RETRY_POLICY = SemanticFrameRetryPolicy()


@dataclass(frozen=True)
class HostConditionEvent:
    event_type: str
    host_condition_event_id: str
    semantic_event_id: str
    run_id: str
    epoch_id: str
    condition_id: str
    sequence_index: int
    host_monotonic_time: float
    lsl_timestamp: float
    observed_at: str
    schema_version: str = HOST_CONDITION_EVENT_SCHEMA

    def validate(self) -> None:
        if self.event_type not in {"CONDITION_START", "CONDITION_END"}:
            raise ValueError("host condition event must be CONDITION_START or CONDITION_END")
        if self.sequence_index < 0 or self.sequence_index > 95:
            raise ValueError("sequence_index must be 0 through 95")
        if not all(
            (
                self.host_condition_event_id,
                self.semantic_event_id,
                self.run_id,
                self.epoch_id,
                self.condition_id,
                self.observed_at,
            )
        ):
            raise ValueError("host condition event identities and observed_at are required")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass(frozen=True)
class AllocationSlotEffect:
    allocation_slot_ref: str
    allocation_slot_entry_digest: str
    scientific_purpose: AcquisitionPurpose
    consumes_formal_slot: bool
    formal_slot_effect: str
    schema_version: str = "allocation_slot_effect.v1"

    def validate(self) -> None:
        if not self.allocation_slot_ref or not self.allocation_slot_entry_digest.startswith("sha256:"):
            raise ValueError("allocation slot identity and digest are required")
        if self.scientific_purpose is not AcquisitionPurpose.MAIN_EXPERIMENT:
            if self.consumes_formal_slot or self.formal_slot_effect != "none":
                raise ValueError("nonformal attempts can have no formal slot effect")
        elif self.consumes_formal_slot and self.formal_slot_effect not in {
            "reserved", "completed", "invalidated"
        }:
            raise ValueError("a formal slot consumer requires an explicit formal effect")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        result = asdict(self)
        result["scientific_purpose"] = self.scientific_purpose.value
        return result


class RecordingQualityFlag(IntFlag):
    VALID = 1 << 0
    RAILED = 1 << 1
    SHORT_CHANNEL_ROW = 1 << 2
    NONNUMERIC = 1 << 3
    NONFINITE = 1 << 4
    DUPLICATE_TIMESTAMP = 1 << 5
    DECREASING_TIMESTAMP = 1 << 6
    PACKET_GAP = 1 << 7
    PLACEHOLDER_COMPATIBILITY = 1 << 8
    PARSE_FAILURE = 1 << 9
    MAPPING_CONFLICT = 1 << 10


def purpose_evidence_fields(purpose: AcquisitionPurpose) -> dict[str, Any]:
    """Return authoritative nonconfirmatory/report-marking fields."""

    policy = PURPOSE_POLICIES[purpose]
    marking = policy.report_marking_directive
    return {
        "scientific_purpose": purpose.value,
        "scientific_analysis_allowed": bool(policy.scientific_analysis_allowed),
        "main_experiment_slot_eligible": bool(policy.main_experiment_slot_eligible),
        "confirmatory_eligible": bool(policy.main_experiment_slot_eligible),
        "formal_readiness": False,
        "required_report_markings": [marking] if marking else [],
    }


def marker_authority_withdrawal_cause(board_manager: Any) -> str | None:
    """The plain cause when a recovery-required verdict withdrew the marker authority.

    ``None`` when the board does not require configuration recovery (the
    authority was absent for another reason, and the plain message stands).
    Read-only: it only reads ``recovery_required`` / ``recovery_reason``.
    """

    if not bool(getattr(board_manager, "recovery_required", False)):
        return None
    reason = str(getattr(board_manager, "recovery_reason", "") or "").strip()
    detail = f" ({reason})" if reason else ""
    return f"board configuration recovery was required{detail}, which withdrew the marker-mode authority"


__all__ = [
    "AllocationSlotEffect",
    "DEFAULT_SEMANTIC_FRAME_RETRY_POLICY",
    "HostConditionEvent",
    "RecordingQualityFlag",
    "SemanticFrameRetryPolicy",
    "marker_authority_withdrawal_cause",
    "purpose_evidence_fields",
]
