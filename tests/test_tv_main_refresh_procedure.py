"""A technical-validation Run exercises Main's refresh-change procedure.

Allowed differences from Main: the purpose label, Main-only authority / slot /
freeze bookkeeping, and the Main QC finaliser. Everything else (boundary
policy, escalation, abort on mismatch, initial-condition preparation) is the
same code and the same values.
"""

from __future__ import annotations

from dataclasses import asdict, fields

import pytest

from eeg.acquisition.compact_boundary import (
    CompactBoundaryPolicy,
    main_refresh_adherence_boundary_policy,
)
from eeg.operational_qc.tv_refresh_rows import ROW_METRICS, score_tv_refresh_rows
from eeg.protocol_execution import (
    ProtocolBlock,
    ProtocolConductor,
    ProtocolExecutionError,
    ProtocolExecutionPlan,
    _timed_sequence_intervals,
    build_execution_plan,
)
from eeg.protocols import PROTOCOL_REGISTRY
from eeg.protocols.run_manager import ProtocolRunManager
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from tests.test_main_refresh_settling import (
    RecordingBoard,
    RecordingManager,
    RecordingRuntime,
    SemanticStub,
    VirtualClock,
)
from vr.refresh_state import policy_profile

APPROVED_S = 2.5
MAIN_POLICY_ID = "experiment1_main_refresh_adherence_boundary.v1"
ELEVEN_STEPS = [
    "previous_epoch_finalized", "refresh_request_completed", "webxr_completion_observed",
    "adb_mode_verified", "evidence_overlay_displayed", "screenshot_capture_verified",
    "pure_white_restored", "post_restoration_settled", "semantic_or_timestamp_observed",
    "board_marker_ready", "retained_condition_started",
]


def _plan(purpose: str, rates=(72, 90), *, approved_s: float = APPROVED_S) -> ProtocolExecutionPlan:
    blocks = tuple(
        ProtocolBlock(
            index=index, condition_id=f"c-{index:03d}", visual_state="WHITE", rate_hz=rate,
            duration_s=10.0, condition=f"WHITE_{rate}HZ", permutation_index=0,
            position_in_permutation=index + 1,
        )
        for index, rate in enumerate(rates)
    )
    return ProtocolExecutionPlan(
        run_id=f"{purpose.lower()}-refresh-test",
        hypothesis_name="aliasing_nyquist_proof",
        blocks=blocks,
        design={
            "scientific_purpose": purpose,
            "acquisition_mode": purpose.lower(),
            "phase7a1_attempt": True,
            "main_refresh_adherence_enabled": True,
            "quest_refresh_policy": "experiment1_main_refresh_adherence",
            "refresh_reset_buffer_s": approved_s,
            "approved_refresh_stabilization_s": approved_s,
            "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
        },
    )


class _MismatchRuntime(RecordingRuntime):
    """Headset never reaches the requested rate."""

    async def prepare_quest_refresh(self, run_id, block, *, same_rate, policy_name):
        result = await super().prepare_quest_refresh(
            run_id, block, same_rate=same_rate, policy_name=policy_name
        )
        result["verification_status"] = "mismatch"
        result["invalidation_reasons"] = ["adb_active_mode_mismatch"]
        return result


class _AbortAuditRuntime(RecordingRuntime):
    """Retained-adherence escalation asks the Run to abort."""

    async def post_epoch_quest_refresh_audit(self, revision):
        return {"refresh_revision": revision, "status": "escalated", "abort_run_requested": True}


async def _run(purpose: str, rates=(72, 90), runtime_cls=RecordingRuntime):
    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    runtime = runtime_cls(clock, timeline)
    conductor = ProtocolConductor(
        manager, RecordingBoard(clock, timeline), runtime,
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()

    async def capture_epoch(_plan, block, *, refresh_context=None):
        return {
            "capture_status": "completed", "capture_attempted": True,
            "capture_completed": True, "capture_failed": False,
            "omitted_by_policy": False,
            "refresh_revision": (refresh_context or {}).get("refresh_revision"),
        }

    conductor._capture_epoch_screenshot = capture_epoch
    plan = _plan(purpose, rates)
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    for interval in _timed_sequence_intervals(plan):
        await conductor._run_timed_interval(plan, interval)
    return manager, runtime, plan


def _completed_boundaries(manager) -> list[dict]:
    return [
        payload["compact_boundary"]
        for kind, payload in manager.events
        if kind == "quest_refresh_upcoming_epoch_ready" and payload["marker_pending"] is False
    ]


@pytest.mark.asyncio
async def test_tv_run_goes_through_all_eleven_steps_in_order_with_main_policy_id():
    manager, _runtime, _plan_ = await _run("TECHNICAL_VALIDATION", (72, 90))
    boundaries = _completed_boundaries(manager)
    assert len(boundaries) == 2
    for boundary in boundaries:
        assert boundary["rate_changed"] is True
        assert [event["step"] for event in boundary["events"]] == ELEVEN_STEPS
        assert boundary["policy"]["policy_id"] == MAIN_POLICY_ID
        assert boundary["policy"]["post_restoration_minimum_s"] == APPROVED_S
        assert boundary["excluded_boundary_complete"] is True
    assert boundaries[0]["boundary_role"] == "initial_condition_preparation"
    initial = [p for kind, p in manager.events if kind == "initial_condition_preparation"]
    assert initial and initial[0]["boundary_role"] == "initial_condition_preparation"


@pytest.mark.asyncio
async def test_tv_same_rate_boundary_has_main_ten_steps():
    manager, _runtime, _plan_ = await _run("TECHNICAL_VALIDATION", (90, 90))
    same = _completed_boundaries(manager)[1]
    assert same["rate_changed"] is False
    assert [event["step"] for event in same["events"]] == [
        s for s in ELEVEN_STEPS if s != "refresh_request_completed"
    ]
    assert same["policy"]["policy_id"] == MAIN_POLICY_ID


@pytest.mark.asyncio
async def test_tv_and_main_boundary_policies_match_field_by_field():
    tv_manager, _r1, _p1 = await _run("TECHNICAL_VALIDATION", (72, 90, 90))
    main_manager, _r2, _p2 = await _run("MAIN_EXPERIMENT", (72, 90, 90))
    expected = asdict(main_refresh_adherence_boundary_policy(APPROVED_S))
    # Every dataclass field is compared, so a field added later cannot drift.
    assert set(expected) == {item.name for item in fields(CompactBoundaryPolicy)}
    tv, main = _completed_boundaries(tv_manager), _completed_boundaries(main_manager)
    assert len(tv) == len(main) == 3
    for tv_boundary, main_boundary in zip(tv, main):
        assert tv_boundary["policy"] == main_boundary["policy"] == expected
        # Same steps, same order, same roles, same rate-change classification.
        assert [e["step"] for e in tv_boundary["events"]] == [e["step"] for e in main_boundary["events"]]
        assert tv_boundary["boundary_role"] == main_boundary["boundary_role"]
        assert tv_boundary["rate_changed"] == main_boundary["rate_changed"]
    assert expected["technical_validation_only"] is False
    assert expected["main_operational_qc_only"] is True
    assert expected["adb_verification_timeout_s"] == 10.0  # D-97


def test_tv_and_main_share_the_refresh_policy_profile_with_escalation_on():
    profile = policy_profile("experiment1_main_refresh_adherence")
    assert profile.thresholds["escalation_enabled"] is True
    assert policy_profile("technical_pilot_provisional").thresholds["escalation_enabled"] is False


def test_tv_and_main_execution_plans_differ_only_in_purpose_labels():
    def design(purpose: str) -> dict:
        return build_execution_plan(
            PROTOCOL_REGISTRY["aliasing_nyquist_proof"],
            run_id="plan-parity",
            config={
                "block_duration_s": 10.0,
                "refresh_stabilization_s": APPROVED_S,
                "approved_refresh_stabilization_s": APPROVED_S,
                "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
                "scientific_purpose": purpose,
                "main_refresh_adherence_enabled": True,
                "quest_refresh_policy": "experiment1_main_refresh_adherence",
                "phase7a1_attempt": {"run_id": "isolated-plan-test"},
            },
        ).design

    tv, main = design("TECHNICAL_VALIDATION"), design("MAIN_EXPERIMENT")
    differing = {key for key in set(tv) | set(main) if tv.get(key) != main.get(key)}
    assert differing == {"scientific_purpose"}
    assert tv["initial_condition_preparation_count"] == 1
    assert tv["inter_epoch_boundary_count"] == 95


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"])
async def test_headset_mismatch_stops_the_run_exactly_as_it_stops_main(purpose):
    with pytest.raises(ProtocolExecutionError) as excinfo:
        await _run(purpose, (72, 90), _MismatchRuntime)
    # eeg-review N3: plain words; the codes stay on the refresh record
    assert str(excinfo.value) == (
        "Quest refresh unconfirmed for c-000: the headset's display mode or frame timing did not match "
        "the requested 72 Hz, so the Run stopped before this epoch was recorded. Check that the headset "
        "is awake with its page open, then start the Run again from this page."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"])
async def test_retained_adherence_escalation_aborts_the_run_exactly_as_main(purpose):
    with pytest.raises(ProtocolExecutionError) as excinfo:
        await _run(purpose, (72, 90), _AbortAuditRuntime)
    assert str(excinfo.value) == (
        "Versioned Quest retained-adherence escalation requested run abort"
    )


@pytest.mark.asyncio
async def test_unsupported_purpose_is_still_refused_the_main_path():
    with pytest.raises(ProtocolExecutionError, match="requires MAIN_EXPERIMENT or TECHNICAL_VALIDATION"):
        await _run("PIPELINE_TEST", (72, 90))


@pytest.mark.asyncio
async def test_rows_10_to_16_are_scored_and_reported_for_a_full_96_epoch_tv_run():
    rates = (72, 72, 80, 90) * 24  # includes same-rate joins
    manager, runtime, _plan_ = await _run("TECHNICAL_VALIDATION", rates)
    runtime_doc = {
        "quest_refresh_results": runtime.results,
        "events": [{"type": kind, "payload": payload} for kind, payload in manager.events],
    }
    report = score_tv_refresh_rows(runtime_doc, APPROVED_S)
    assert report["schema_version"] == "tv_refresh_rows_10_16.v1"
    scored = [row["row"] for row in report["rows"]]
    assert scored == list(range(10, 16))  # D-112: rows 10-15 only; row 16 is gone
    assert {row["status"] for row in report["rows"]} <= {"passed", "failed"}
    by_name = {row["name"]: row for row in report["rows"]}
    # Limits are Main's own, at the approved settling.
    assert by_name["post_restoration_settling_interval_min_s"]["limit"] == APPROVED_S
    assert by_name["adb_verification_timeout_max_s"]["limit"] == 10.0
    assert "refresh_adherence_tolerance_max_hz" not in by_name  # D-112: row 16 is gone
    assert by_name["post_restoration_settling_interval_min_s"]["status"] == "passed"
    assert report["reported_only"] is True
    assert report["refresh_evidence_flags"]["retained_adherence_complete"] is True


def test_rows_report_fails_a_short_settling_and_marks_missing_evidence_not_evaluable():
    empty = score_tv_refresh_rows({"quest_refresh_results": [], "events": []}, APPROVED_S)
    assert empty["overall"] == "not_evaluable"
    assert all(row["status"] == "not_evaluable" for row in empty["rows"])
