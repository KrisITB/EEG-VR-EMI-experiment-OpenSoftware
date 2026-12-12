"""Event-completion boundary state for refresh-evidence acquisition policies."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable


class BoundaryStep(str, Enum):
    PREVIOUS_EPOCH_FINALIZED = "previous_epoch_finalized"
    REFRESH_REQUEST_COMPLETED = "refresh_request_completed"
    WEBXR_COMPLETION_OBSERVED = "webxr_completion_observed"
    ADB_MODE_VERIFIED = "adb_mode_verified"
    EVIDENCE_OVERLAY_DISPLAYED = "evidence_overlay_displayed"
    SCREENSHOT_CAPTURE_VERIFIED = "screenshot_capture_verified"
    PURE_WHITE_RESTORED = "pure_white_restored"
    POST_RESTORATION_SETTLED = "post_restoration_settled"
    SEMANTIC_OR_TIMESTAMP_OBSERVED = "semantic_or_timestamp_observed"
    BOARD_MARKER_READY = "board_marker_ready"
    RETAINED_CONDITION_STARTED = "retained_condition_started"


#: (operator) the headset may take up to 10 s to
#: confirm a new refresh rate. This ONE value is the runtime ADB verification
#: timeout in every boundary policy below and the quality-limit row 12 limit
#: (``adb_verification_timeout_max_s``, which ``qc_record`` reads off the
#: policy); ``config/study_config.yaml`` carries copies that
#: ``tests/test_d97_adb_verification_limit.py`` keeps equal to it. It was 8.0.
ADB_VERIFICATION_TIMEOUT_S = 10.0

#: the overall limit of every boundary between conditions, whether or
#: not the rate changes, is the approved settling time plus this many seconds
#: (it was plus 15 s). A maximum: each boundary step ends as soon as its
#: evidence arrives.
BOUNDARY_LIMIT_OVER_SETTLING_S = 20.0

#: the screenshot limit (quality-limit row 13) is 15 s (it was 10 s).
#: Rows 13 and 14 are checked on the Run's record after the Run, not during it
#: ``config/study_config.yaml`` carries copies that
#: ``tests/test_d113_wait_limits.py`` keeps equal to this constant.
SCREENSHOT_TIMEOUT_S = 15.0

#: The post-restoration settling check's float tolerance (unchanged since the
#: check was written; it absorbs float rounding only, never a short wait).
SETTLING_TOLERANCE_S = 1e-9


class SettlingIncompleteError(RuntimeError):
    """The post-restoration minimum settling interval was not reached.

    Carries the full-precision readings that judged it (``diagnostics``) so a
    recurrence is diagnosable from the Run's files: the elapsed interval, the
    minimum, the ``pure_white_restored`` stamp, the clock reading that judged
    it, and which clock that was. The message keeps the historical prefix.
    """

    MESSAGE = "post-restoration minimum settling interval is incomplete"

    def __init__(self, diagnostics: dict[str, Any]) -> None:
        self.diagnostics = dict(diagnostics)
        detail = ", ".join(f"{key}={value!r}" for key, value in self.diagnostics.items())
        super().__init__(f"{self.MESSAGE}: {detail}" if detail else self.MESSAGE)


@dataclass(frozen=True)
class CompactBoundaryPolicy:
    policy_id: str
    post_restoration_minimum_s: float
    changed_rate_timeout_s: float
    same_rate_timeout_s: float
    screenshot_timeout_s: float
    adb_verification_timeout_s: float
    marker_readiness_timeout_s: float
    technical_validation_only: bool
    hardware_qc_approved: bool
    main_operational_qc_only: bool = False
    requires_external_main_readiness: bool = False

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if name.endswith("_s") and float(value) <= 0.0:
                raise ValueError(f"{name} must be positive")
        if self.post_restoration_minimum_s < 2.0 and not (
            self.technical_validation_only
            or self.hardware_qc_approved
            or (
                self.main_operational_qc_only
                and self.requires_external_main_readiness
            )
        ):
            raise ValueError("sub-two-second settling is not a production default")


PRODUCTION_COMPACT_BOUNDARY_POLICY = CompactBoundaryPolicy(
    policy_id="compact_evidence_completion_production_disabled_v1",
    post_restoration_minimum_s=2.0,
    changed_rate_timeout_s=15.0,
    same_rate_timeout_s=8.0,
    screenshot_timeout_s=SCREENSHOT_TIMEOUT_S,
    adb_verification_timeout_s=ADB_VERIFICATION_TIMEOUT_S,
    marker_readiness_timeout_s=4.0,
    technical_validation_only=False,
    hardware_qc_approved=False,
)

#: Governs NON-FORMAL paths only (rehearsal, drill, non-formal Phase 6B Runs with no Main or
#: technical-validation adherence procedure) and the numbers the limits press writes into the
#: record's rows 10-15. A formal Main or technical-validation Run is built from
#: ``main_refresh_adherence_boundary_policy`` instead (renamed from
#: ``TECHNICAL_VALIDATION_COMPACT_BOUNDARY_POLICY`` once TV Runs took Main's procedure).
NONFORMAL_COMPACT_BOUNDARY_POLICY = CompactBoundaryPolicy(
    policy_id="compact_evidence_completion_technical_candidate_v1",
    post_restoration_minimum_s=0.5,
    changed_rate_timeout_s=15.0,
    same_rate_timeout_s=8.0,
    screenshot_timeout_s=SCREENSHOT_TIMEOUT_S,
    adb_verification_timeout_s=ADB_VERIFICATION_TIMEOUT_S,
    marker_readiness_timeout_s=4.0,
    technical_validation_only=True,
    hardware_qc_approved=False,
)


def main_refresh_adherence_boundary_policy(
    approved_refresh_stabilization_s: float,
) -> CompactBoundaryPolicy:
    """Build the Main boundary from the attempt-frozen investigator approval."""

    approved_s = float(approved_refresh_stabilization_s)
    if approved_s <= 0.0:
        raise ValueError("approved Main refresh stabilization must be positive")
    return CompactBoundaryPolicy(
        policy_id="experiment1_main_refresh_adherence_boundary.v1",
        post_restoration_minimum_s=approved_s,
        changed_rate_timeout_s=max(15.0, approved_s + BOUNDARY_LIMIT_OVER_SETTLING_S),
        same_rate_timeout_s=max(8.0, approved_s + BOUNDARY_LIMIT_OVER_SETTLING_S),
        screenshot_timeout_s=SCREENSHOT_TIMEOUT_S,
        adb_verification_timeout_s=ADB_VERIFICATION_TIMEOUT_S,
        marker_readiness_timeout_s=4.0,
        technical_validation_only=False,
        hardware_qc_approved=False,
        main_operational_qc_only=True,
        requires_external_main_readiness=True,
    )


@dataclass(frozen=True)
class BoundaryEvent:
    step: BoundaryStep
    monotonic_s: float
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step.value,
            "monotonic_s": self.monotonic_s,
            "evidence": self.evidence,
        }


@dataclass
class CompactEvidenceBoundary:
    boundary_identity: str
    run_id: str
    sequence_index: int
    rate_changed: bool
    policy: CompactBoundaryPolicy
    monotonic_clock: Callable[[], float] = time.monotonic
    boundary_role: str = "pre_epoch_excluded_boundary"
    #: Which clock ``monotonic_clock`` reads (diagnostics only), e.g.
    #: ``event_loop:uvloop.Loop.time`` on the live server.
    clock_source: str = "time.monotonic"
    _events: list[BoundaryEvent] = field(default_factory=list)
    _failure: dict[str, Any] | None = field(default=None, init=False)
    _started_at: float = field(init=False)

    def __post_init__(self) -> None:
        if not str(self.boundary_identity).strip() or not str(self.run_id).strip():
            raise ValueError("boundary and Run identities are required")
        self._started_at = float(self.monotonic_clock())

    @property
    def events(self) -> tuple[BoundaryEvent, ...]:
        return tuple(self._events)

    @property
    def retained_started(self) -> bool:
        return bool(
            self._events
            and self._events[-1].step is BoundaryStep.RETAINED_CONDITION_STARTED
        )

    def _expected_steps(self) -> tuple[BoundaryStep, ...]:
        prefix = (BoundaryStep.PREVIOUS_EPOCH_FINALIZED,)
        refresh = (BoundaryStep.REFRESH_REQUEST_COMPLETED,) if self.rate_changed else ()
        return prefix + refresh + (
            BoundaryStep.WEBXR_COMPLETION_OBSERVED,
            BoundaryStep.ADB_MODE_VERIFIED,
            BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED,
            BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED,
            BoundaryStep.PURE_WHITE_RESTORED,
            BoundaryStep.POST_RESTORATION_SETTLED,
            BoundaryStep.SEMANTIC_OR_TIMESTAMP_OBSERVED,
            BoundaryStep.BOARD_MARKER_READY,
            BoundaryStep.RETAINED_CONDITION_STARTED,
        )

    def complete(
        self,
        step: BoundaryStep | str,
        evidence: dict[str, Any] | None = None,
        *,
        monotonic_s: float | None = None,
    ) -> BoundaryEvent:
        """Record a step as done.

        ``monotonic_s`` stamps the step with an earlier reading of this
        boundary's clock instead of now. uses it so a changed-rate
        boundary's ``refresh_request_completed`` carries the moment the
        request was sent, before the ADB re-read, and the recorded
        headset-verification time (``adb_mode_verified`` minus that stamp)
        therefore includes the re-read. The stamp must not be in the future or
        before the previous step; the boundary timeout is still judged against
        the real clock.
        """

        requested = BoundaryStep(step)
        if self.retained_started:
            raise RuntimeError("no command, wait, or evidence operation may occur after retained start")
        expected = self._expected_steps()
        ordinal = len(self._events)
        if ordinal >= len(expected) or requested is not expected[ordinal]:
            required = expected[ordinal].value if ordinal < len(expected) else "none"
            raise RuntimeError(f"boundary step {requested.value} is out of order; expected {required}")
        now = float(self.monotonic_clock())
        stamp = now
        if monotonic_s is not None:
            stamp = float(monotonic_s)
            previous = self._events[-1].monotonic_s if self._events else self._started_at
            if stamp > now or stamp < previous:
                raise ValueError(
                    "an explicit step stamp must lie between the previous step and now"
                )
        event = BoundaryEvent(requested, stamp, dict(evidence or {}))
        self._assert_timeout(now)
        self._events.append(event)
        return event

    def _assert_timeout(self, now: float) -> None:
        timeout = (
            self.policy.changed_rate_timeout_s
            if self.rate_changed else self.policy.same_rate_timeout_s
        )
        if now - self._started_at > timeout:
            raise TimeoutError(
                f"compact {'changed' if self.rate_changed else 'same'}-rate boundary exceeded {timeout:.3f}s"
            )

    def _restored_event(self) -> BoundaryEvent:
        restored = next((
            event for event in self._events
            if event.step is BoundaryStep.PURE_WHITE_RESTORED
        ), None)
        if restored is None:
            raise RuntimeError("pure white has not been restored")
        return restored

    def settling_remaining_s(self) -> float:
        """Seconds still owed of the post-restoration minimum on this boundary's
        own clock (zero or negative once it has elapsed)."""

        restored = self._restored_event()
        elapsed = float(self.monotonic_clock()) - restored.monotonic_s
        return float(self.policy.post_restoration_minimum_s) - elapsed

    def settling_diagnostics(self, *, settling_topup_sleeps: int | None = None) -> dict[str, Any]:
        """Full-precision readings of the settling judgement, read now."""

        restored = self._restored_event()
        now = float(self.monotonic_clock())
        elapsed = now - restored.monotonic_s
        minimum = float(self.policy.post_restoration_minimum_s)
        diagnostics: dict[str, Any] = {
            "boundary_identity": self.boundary_identity,
            "elapsed_s": elapsed,
            "minimum_s": minimum,
            "shortfall_s": minimum - elapsed,
            "tolerance_s": SETTLING_TOLERANCE_S,
            "restored_monotonic_s": restored.monotonic_s,
            "now_monotonic_s": now,
            "clock_source": self.clock_source,
        }
        if settling_topup_sleeps is not None:
            diagnostics["settling_topup_sleeps"] = int(settling_topup_sleeps)
        return diagnostics

    def assert_settling_elapsed(self, *, settling_topup_sleeps: int | None = None) -> float:
        diagnostics = self.settling_diagnostics(settling_topup_sleeps=settling_topup_sleeps)
        elapsed = diagnostics["elapsed_s"]
        if elapsed + SETTLING_TOLERANCE_S < self.policy.post_restoration_minimum_s:
            raise SettlingIncompleteError(diagnostics)
        return elapsed

    def mark_failed(self, failure: dict[str, Any]) -> None:
        """Mark this boundary failed so its evidence record says so and why."""

        self._failure = dict(failure)

    def evidence(self) -> dict[str, Any]:
        return {
            "schema_version": "compact_evidence_completion_boundary.v1",
            "boundary_identity": self.boundary_identity,
            "run_id": self.run_id,
            "sequence_index": self.sequence_index,
            "rate_changed": self.rate_changed,
            "boundary_role": self.boundary_role,
            "policy": asdict(self.policy),
            "events": [event.to_dict() for event in self._events],
            "retained_started": self.retained_started,
            "excluded_boundary_complete": self.retained_started,
            "active_operations_inside_retained": False,
            "clock_source": self.clock_source,
            "boundary_failed": self._failure is not None,
            **({"failure": dict(self._failure)} if self._failure is not None else {}),
        }


__all__ = [
    "ADB_VERIFICATION_TIMEOUT_S", "BoundaryEvent", "BoundaryStep", "CompactBoundaryPolicy",
    "CompactEvidenceBoundary", "PRODUCTION_COMPACT_BOUNDARY_POLICY",
    "NONFORMAL_COMPACT_BOUNDARY_POLICY", "SETTLING_TOLERANCE_S", "SettlingIncompleteError",
    "main_refresh_adherence_boundary_policy",
]
