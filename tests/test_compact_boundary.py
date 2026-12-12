from __future__ import annotations

import pytest

from eeg.acquisition.compact_boundary import (
    BoundaryStep,
    CompactBoundaryPolicy,
    CompactEvidenceBoundary,
    PRODUCTION_COMPACT_BOUNDARY_POLICY,
    NONFORMAL_COMPACT_BOUNDARY_POLICY,
)


class Clock:
    def __init__(self):
        self.value = 10.0

    def __call__(self):
        return self.value

    def advance(self, seconds: float):
        self.value += seconds


def _finish(boundary: CompactEvidenceBoundary, clock: Clock, *, changed: bool):
    boundary.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED)
    if changed:
        boundary.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED)
    boundary.complete(BoundaryStep.WEBXR_COMPLETION_OBSERVED)
    boundary.complete(BoundaryStep.ADB_MODE_VERIFIED)
    boundary.complete(BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED, {"background": "#FFFFFF"})
    boundary.complete(BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED)
    boundary.complete(BoundaryStep.PURE_WHITE_RESTORED)
    clock.advance(boundary.policy.post_restoration_minimum_s)
    boundary.assert_settling_elapsed()
    boundary.complete(BoundaryStep.POST_RESTORATION_SETTLED)
    boundary.complete(BoundaryStep.SEMANTIC_OR_TIMESTAMP_OBSERVED)
    boundary.complete(BoundaryStep.BOARD_MARKER_READY)
    boundary.complete(BoundaryStep.RETAINED_CONDITION_STARTED)


def test_changed_rate_compact_boundary_orders_every_completion_event():
    clock = Clock()
    boundary = CompactEvidenceBoundary(
        "run:boundary:1", "run", 1, True,
        NONFORMAL_COMPACT_BOUNDARY_POLICY, clock,
    )
    _finish(boundary, clock, changed=True)
    assert [event.step for event in boundary.events] == list(BoundaryStep)
    evidence = boundary.evidence()
    assert evidence["retained_started"] is True
    assert evidence["active_operations_inside_retained"] is False
    with pytest.raises(RuntimeError, match="after retained start"):
        boundary.complete(BoundaryStep.BOARD_MARKER_READY)


def test_same_rate_boundary_skips_refresh_request_and_uses_short_path():
    clock = Clock()
    boundary = CompactEvidenceBoundary(
        "run:boundary:2", "run", 2, False,
        NONFORMAL_COMPACT_BOUNDARY_POLICY, clock,
    )
    _finish(boundary, clock, changed=False)
    steps = [event.step for event in boundary.events]
    assert BoundaryStep.REFRESH_REQUEST_COMPLETED not in steps
    assert steps[-1] is BoundaryStep.RETAINED_CONDITION_STARTED


def test_overlay_and_screenshot_must_precede_white_restoration_and_retained_start():
    clock = Clock()
    boundary = CompactEvidenceBoundary(
        "run:boundary:3", "run", 3, False,
        NONFORMAL_COMPACT_BOUNDARY_POLICY, clock,
    )
    boundary.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED)
    boundary.complete(BoundaryStep.WEBXR_COMPLETION_OBSERVED)
    boundary.complete(BoundaryStep.ADB_MODE_VERIFIED)
    with pytest.raises(RuntimeError, match="expected evidence_overlay_displayed"):
        boundary.complete(BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED)


def test_half_second_candidate_is_technical_only_and_production_stays_two_seconds():
    assert NONFORMAL_COMPACT_BOUNDARY_POLICY.post_restoration_minimum_s == 0.5
    assert NONFORMAL_COMPACT_BOUNDARY_POLICY.technical_validation_only is True
    assert PRODUCTION_COMPACT_BOUNDARY_POLICY.post_restoration_minimum_s == 2.0
    assert PRODUCTION_COMPACT_BOUNDARY_POLICY.hardware_qc_approved is False
    with pytest.raises(ValueError, match="not a production default"):
        CompactBoundaryPolicy(
            "invalid-production-half-second", 0.5, 10, 5, 5, 5, 5,
            technical_validation_only=False, hardware_qc_approved=False,
        )


def test_settling_and_boundary_timeouts_fail_closed():
    clock = Clock()
    boundary = CompactEvidenceBoundary(
        "run:boundary:4", "run", 4, False,
        NONFORMAL_COMPACT_BOUNDARY_POLICY, clock,
    )
    boundary.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED)
    boundary.complete(BoundaryStep.WEBXR_COMPLETION_OBSERVED)
    boundary.complete(BoundaryStep.ADB_MODE_VERIFIED)
    boundary.complete(BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED)
    boundary.complete(BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED)
    boundary.complete(BoundaryStep.PURE_WHITE_RESTORED)
    with pytest.raises(RuntimeError, match="incomplete"):
        boundary.assert_settling_elapsed()
    clock.advance(9.0)
    with pytest.raises(TimeoutError, match="same-rate boundary"):
        boundary.complete(BoundaryStep.POST_RESTORATION_SETTLED)
    assert boundary.events[-1].step is BoundaryStep.PURE_WHITE_RESTORED
