from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from eeg.contracts.timing import GUARD_HOLD_MARGIN_S
from eeg.protocol_execution import (
    FILTER_ISOLATION_CONTEXT_S,
    ProtocolBlock,
    ProtocolConductor,
    ProtocolExecutionError,
    ProtocolExecutionPlan,
    _timed_sequence_intervals,
    build_execution_plan,
)
from eeg.operational_qc.automation import _refresh_evidence
from eeg.protocols import PROTOCOL_REGISTRY
from vr.refresh_state import policy_profile
from vr.refresh_verification import (
    RETAINED_COVERAGE_RULE,
    RETAINED_WINDOW_VERIFICATION_RULE,
    QuestRefreshCoordinator,
)
from vr.quest_control import QuestService
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID


class VirtualClock:
    def __init__(self) -> None:
        self.value = 0.0

    def now(self) -> float:
        return self.value

    async def sleep(self, duration_s: float) -> None:
        self.value += max(0.0, float(duration_s))


class RecordingManager:
    active_run = None

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.semantic: list[dict] = []
        self.host_events: list[dict] = []

    def record_manifest_event(self, kind: str, payload: dict) -> None:
        self.events.append((kind, payload))

    def record_semantic_marker_evidence(self, payload: dict) -> None:
        self.semantic.append(payload)

    def record_host_condition_event(self, payload: dict) -> None:
        self.host_events.append(payload)

    def status(self) -> dict:
        return {"active": True}


class RecordingBoard:
    def __init__(self, clock: VirtualClock, timeline: list[tuple[str, float, dict]]) -> None:
        self.clock = clock
        self.timeline = timeline

    def push_marker(self, marker: str) -> float:
        marker_type, raw_payload = marker.split(":", 1)
        payload = json.loads(raw_payload)
        self.timeline.append((marker_type, self.clock.now(), payload))
        return self.clock.now()


class SemanticStub:
    def condition_onset(self, **values) -> dict:
        return {
            "semantic_event_id": f"semantic-{values['sequence_index']}",
            "wireless_observation_boundary": {"timeout_s": 0.0},
        }


class RecordingRuntime:
    def __init__(self, clock: VirtualClock, timeline: list[tuple[str, float, dict]]) -> None:
        self.clock = clock
        self.timeline = timeline
        self.revision = 0
        self.results: list[dict] = []

    def _record(self, kind: str, **payload) -> None:
        self.timeline.append((kind, self.clock.now(), payload))

    async def sleep(self, duration_s: float) -> None:
        await self.clock.sleep(duration_s)

    async def broadcast_event(self, _message: dict) -> None:
        return None

    async def send_vr_black(self, _run_id: str, *, reason: str) -> int:
        self._record("BLACK", reason=reason)
        return 1

    async def set_vr_refresh_rate(self, rate_hz: int) -> dict:
        self._record("physical_refresh_request", rate_hz=rate_hz)
        return {"status": "ok", "rate_hz": rate_hz}

    async def prepare_vr_ack(self, _run_id: str, condition_id: str) -> None:
        self._record("prepare_visual_ack", condition_id=condition_id)

    async def send_vr_condition(self, _run_id: str, block: ProtocolBlock, _plan) -> int:
        self._record("WHITE", sequence_index=block.index, rate_hz=block.rate_hz)
        return 1

    async def send_vr_visual_state(self, _run_id: str, block: ProtocolBlock, _plan) -> int:
        # The WHITE-only command before the first verification (same record).
        return await self.send_vr_condition(_run_id, block, _plan)

    async def wait_for_vr_ack(self, _run_id: str, condition_id: str, _timeout: float) -> dict:
        self._record("visual_ack", condition_id=condition_id)
        # The page's own acknowledgement names the applied visual state and, since G6,
        # the evidence panel's visible state as the page reads it.
        return {
            "status": "ok", "visual_state": "WHITE",
            "evidence_overlay_visible": getattr(self, "overlay_visible", False),
            "ack_semantics": (
                "evidence_overlay_hidden" if "#evidence_overlay_hidden" in condition_id
                else "visual_state_applied_only"
            ),
        }

    async def prepare_quest_refresh(
        self, _run_id: str, block: ProtocolBlock, *, same_rate: bool, policy_name: str
    ) -> dict:
        self.revision += 1
        if not same_rate:
            self._record("physical_refresh_request", rate_hz=block.rate_hz)
        self._record("refresh_verification_completed", rate_hz=block.rate_hz)
        result = {
            "condition_id": block.condition_id,
            "sequence_index": block.index,
            "refresh_revision": self.revision,
            "request_id": f"request-{self.revision}",
            "requested_target_rate_hz": block.rate_hz,
            "verified_active_rate_hz": block.rate_hz,
            "adb_active_mode_hz": block.rate_hz,
            "verification_status": "verified",
            "retained_adherence_status": "adherent",
            "threshold_status": {
                "abort_run_requested": False,
                # judged by the v6 retained-window rule (Main QC v6)
                "retained_coverage": {"source": "browser_retained_evidence", "coverage_rule": RETAINED_COVERAGE_RULE},
                "retained_window_verification": {"rule": RETAINED_WINDOW_VERIFICATION_RULE},
            },
            "verification_completed_at": f"virtual:{self.clock.now():.6f}",
            "refresh_command": {
                "status": "not_applicable" if same_rate else "ok",
            },
            "policy_name": policy_name,
        }
        self.results.append(result)
        return result

    async def post_epoch_quest_refresh_audit(self, revision: int) -> dict:
        self._record("post_epoch_audit", revision=revision)
        return {"refresh_revision": revision, "status": "ok"}

    async def show_vr_evidence_overlay(self, _run_id: str, _overlay: dict) -> int:
        self._record("evidence_overlay")
        self.overlay_visible = True
        return 1

    async def restore_vr_pure_white(self, _run_id: str, *, ack_condition_id=None) -> int:
        self._record("pure_white_restored", ack_condition_id=ack_condition_id)
        self.overlay_visible = False
        return 1

    async def attach_quest_refresh_screenshot(self, revision: int, _screenshot: dict) -> dict:
        self._record("screenshot_attached", revision=revision)
        return {"status": "ok"}

    async def start_quest_refresh_retained(self, revision: int, _linkage: dict) -> dict:
        self._record("refresh_retained_started", revision=revision)
        return {"status": "active"}


def _main_plan(rates=(72, 90), *, approved_s: float = 2.5) -> ProtocolExecutionPlan:
    blocks = tuple(
        ProtocolBlock(
            index=index,
            condition_id=f"main-{index:03d}",
            visual_state="WHITE",
            rate_hz=rate,
            duration_s=10.0,
            condition=f"WHITE_{rate}HZ",
            permutation_index=0,
            position_in_permutation=index + 1,
        )
        for index, rate in enumerate(rates)
    )
    return ProtocolExecutionPlan(
        run_id="main-refresh-test",
        hypothesis_name="aliasing_nyquist_proof",
        blocks=blocks,
        design={
            "scientific_purpose": "MAIN_EXPERIMENT",
            "acquisition_mode": "formal",
            "phase7a1_attempt": True,
            "main_refresh_adherence_enabled": True,
            "quest_refresh_policy": "experiment1_main_refresh_adherence",
            "refresh_reset_buffer_s": approved_s,
            "approved_refresh_stabilization_s": approved_s,
            "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
        },
    )


def _event_times(timeline, kind: str) -> list[float]:
    return [timestamp for event, timestamp, _payload in timeline if event == kind]


async def _run_main_path(rates=(72, 90), *, approved_s: float = 2.5):
    clock = VirtualClock()
    timeline: list[tuple[str, float, dict]] = []
    manager = RecordingManager()
    runtime = RecordingRuntime(clock, timeline)
    conductor = ProtocolConductor(
        manager,
        RecordingBoard(clock, timeline),
        runtime,
        monotonic_clock=clock.now,
        deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()

    async def capture_epoch(_plan, block, *, refresh_context=None):
        timeline.append(("screenshot_captured", clock.now(), {"sequence_index": block.index}))
        return {
            "capture_status": "completed",
            "capture_attempted": True,
            "capture_completed": True,
            "capture_failed": False,
            "omitted_by_policy": False,
            "refresh_revision": (refresh_context or {}).get("refresh_revision"),
        }

    conductor._capture_epoch_screenshot = capture_epoch
    plan = _main_plan(rates, approved_s=approved_s)
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    for interval in _timed_sequence_intervals(plan):
        await conductor._run_timed_interval(plan, interval)
    return clock, timeline, manager, runtime, conductor, plan


def _transient_samples(
    *,
    pure_white_restored_s: float,
    selection_start_s: float,
    selection_end_s: float,
    transient_s: float = 1.6,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Test-only 250-SPS authority with a 125-SPS derived wireless view."""

    source_start = pure_white_restored_s
    count = int(math.ceil((selection_end_s - source_start) * 250.0))
    authoritative = []
    for index in range(count):
        timestamp = source_start + index / 250.0
        transition = timestamp < pure_white_restored_s + transient_s
        authoritative.append({
            "timestamp_s": timestamp,
            "transition": transition,
            "value": (
                10.0 + 0.25 * index
                if transition
                else math.sin(2.0 * math.pi * 90.0 * (timestamp - source_start))
            ),
        })
    retained_sd = [
        sample for sample in authoritative
        if selection_start_s <= sample["timestamp_s"] < selection_end_s
    ]
    retained_wireless = [
        sample for sample in authoritative[::2]
        if selection_start_s <= sample["timestamp_s"] < selection_end_s
    ]
    return authoritative, retained_sd, retained_wireless


@pytest.mark.asyncio
async def test_changed_rate_main_waits_from_white_restoration_before_retained_start():
    _clock, timeline, _manager, _runtime, _conductor, _plan = await _run_main_path()

    condition_starts = _event_times(timeline, "CONDITION_START")
    condition_ends = _event_times(timeline, "CONDITION_END")
    destination_requests = [
        timestamp
        for kind, timestamp, payload in timeline
        if kind == "physical_refresh_request" and payload["rate_hz"] == 90
    ]
    white_restorations = _event_times(timeline, "pure_white_restored")
    verification_completed = _event_times(timeline, "refresh_verification_completed")

    assert condition_ends[0] <= destination_requests[-1]
    assert destination_requests[-1] <= white_restorations[-1]
    assert verification_completed[-1] <= white_restorations[-1]
    assert condition_starts[1] - white_restorations[-1] >= 2.5
    assert condition_ends[1] - condition_starts[1] == pytest.approx(10.0)
    assert not _event_times(timeline, "BLACK")
    assert not [
        (kind, timestamp)
        for kind, timestamp, _payload in timeline
        if timestamp > condition_starts[1] and timestamp < condition_ends[1]
        and kind in {
            "physical_refresh_request", "WHITE", "BLACK", "visual_ack",
            "refresh_verification_completed", "evidence_overlay",
            "screenshot_captured", "screenshot_attached", "pure_white_restored",
            "refresh_retained_started",
        }
    ]


@pytest.mark.asyncio
async def test_transient_contamination_is_excluded_from_sd_and_derived_wireless():
    _clock, timeline, *_rest = await _run_main_path()
    restored = _event_times(timeline, "pure_white_restored")[-1]
    retained_start = _event_times(timeline, "CONDITION_START")[1]
    retained_end = _event_times(timeline, "CONDITION_END")[1]
    authoritative, retained_sd, retained_wireless = _transient_samples(
        pure_white_restored_s=restored,
        selection_start_s=retained_start,
        selection_end_s=retained_end,
    )

    excluded = [sample for sample in authoritative if sample["timestamp_s"] < retained_start]
    assert any(sample["transition"] for sample in excluded)
    assert retained_start - restored >= 2.5
    assert sum(sample["transition"] for sample in retained_sd) == 0
    assert sum(sample["transition"] for sample in retained_wireless) == 0
    assert any(not sample["transition"] for sample in retained_sd)
    assert retained_end - retained_start == pytest.approx(10.0)
    assert len(retained_sd) == 2500
    assert len(retained_wireless) == 1250


def test_transient_negative_control_detects_insufficient_wait_overlap():
    _authoritative, retained_sd, retained_wireless = _transient_samples(
        pure_white_restored_s=0.0,
        selection_start_s=0.5,
        selection_end_s=10.5,
    )
    assert sum(sample["transition"] for sample in retained_sd) == 275
    assert sum(sample["transition"] for sample in retained_wireless) > 0


@pytest.mark.asyncio
async def test_same_rate_join_skips_physical_transition_but_keeps_global_wait():
    _clock, timeline, manager, _runtime, _conductor, _plan = await _run_main_path((90, 90))
    starts = _event_times(timeline, "CONDITION_START")
    ends = _event_times(timeline, "CONDITION_END")
    restorations = _event_times(timeline, "pure_white_restored")
    physical = _event_times(timeline, "physical_refresh_request")

    assert len(physical) == 1  # initial preparation only; no redundant join command
    assert not _event_times(timeline, "BLACK")
    assert starts[1] - restorations[-1] >= 2.5
    assert ends[1] - starts[1] == pytest.approx(10.0)
    completed = [
        payload["compact_boundary"]
        for kind, payload in manager.events
        if kind == "quest_refresh_upcoming_epoch_ready"
        and payload["sequence_index"] == 1
        and payload["marker_pending"] is False
    ]
    assert completed[-1]["excluded_boundary_complete"] is True
    assert completed[-1]["rate_changed"] is False


@pytest.mark.asyncio
async def test_first_epoch_has_separate_initial_preparation_and_full_wait():
    _clock, timeline, manager, _runtime, _conductor, _plan = await _run_main_path((72, 90))
    first_start = _event_times(timeline, "CONDITION_START")[0]
    first_end = _event_times(timeline, "CONDITION_END")[0]
    first_restoration = _event_times(timeline, "pure_white_restored")[0]
    initial = [payload for kind, payload in manager.events if kind == "initial_condition_preparation"]

    assert initial and initial[0]["boundary_role"] == "initial_condition_preparation"
    assert initial[0]["boundary_index"] is None
    assert initial[0]["initial_preparation_index"] == 0
    assert first_start - first_restoration >= 2.5
    assert first_end - first_start == pytest.approx(10.0)
    marker_types = [kind for kind, _time, _payload in timeline]
    assert "INITIAL_CONDITION_PREPARATION_START" in marker_types
    assert "INITIAL_CONDITION_PREPARATION_END" in marker_types


def test_main_plan_keeps_96_retained_epochs_and_95_inter_epoch_boundaries():
    plan = build_execution_plan(
        PROTOCOL_REGISTRY["aliasing_nyquist_proof"],
        run_id="main-plan-structure",
        config={
            "block_duration_s": 10.0,
            "refresh_stabilization_s": 2.5,
            "approved_refresh_stabilization_s": 2.5,
            "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
            "scientific_purpose": "MAIN_EXPERIMENT",
            "main_refresh_adherence_enabled": True,
            "quest_refresh_policy": "experiment1_main_refresh_adherence",
            "phase7a1_attempt": {"run_id": "isolated-plan-test"},
        },
    )
    intervals = _timed_sequence_intervals(plan)
    assert plan.planned_blocks == 96
    assert sum(item.interval_type == "stimulus_epoch" for item in intervals) == 96
    assert sum(item.interval_type == "filter_isolation_guard" for item in intervals) == 96
    assert sum(item.interval_type == "refresh_stabilization" for item in intervals) == 95
    assert plan.design["initial_condition_preparation_count"] == 1
    assert plan.design["initial_condition_preparation_role"] == (
        "excluded_pre_first_not_inter_epoch_boundary"
    )


@pytest.mark.asyncio
async def test_filter_guard_precedes_changed_rate_request_and_covers_final_epoch():
    _clock, timeline, _manager, _runtime, _conductor, _plan = await _run_main_path((72, 90))
    ends = _event_times(timeline, "CONDITION_END")
    starts = _event_times(timeline, "FILTER_ISOLATION_GUARD_START")
    guard_ends = _event_times(timeline, "FILTER_ISOLATION_GUARD_END")
    requests = [
        timestamp for kind, timestamp, payload in timeline
        if kind == "physical_refresh_request" and payload["rate_hz"] == 90
    ]

    assert len(starts) == len(guard_ends) == len(ends) == 2
    assert starts[0] >= ends[0]
    assert guard_ends[0] - starts[0] >= FILTER_ISOLATION_CONTEXT_S
    assert requests[-1] >= guard_ends[0]
    assert starts[-1] >= ends[-1]
    assert guard_ends[-1] - starts[-1] >= FILTER_ISOLATION_CONTEXT_S
    # D-76 (b): the software holds the guard 50 ms beyond the 1.5 s minimum.
    assert GUARD_HOLD_MARGIN_S == 0.050
    hold_s = FILTER_ISOLATION_CONTEXT_S + GUARD_HOLD_MARGIN_S
    assert guard_ends[0] - starts[0] >= hold_s - 1e-9
    assert guard_ends[-1] - starts[-1] >= hold_s - 1e-9


@pytest.mark.asyncio
async def test_managed_90_to_120_boundary_requests_and_verifies_both_rates():
    """P10 fix round (QA F2): on the managed WHITE boundary the Quest rate is
    requested and verified for both conditions, each before its CONDITION_START."""
    _clock, timeline, _manager, runtime, _conductor, _plan = await _run_main_path((90, 120))
    requests = [payload["rate_hz"] for kind, _t, payload in timeline if kind == "physical_refresh_request"]
    verified = [payload["rate_hz"] for kind, _t, payload in timeline if kind == "refresh_verification_completed"]
    assert requests == [90, 120]
    assert verified == [90, 120]
    assert [r["verified_active_rate_hz"] for r in runtime.results] == [90, 120]
    starts = _event_times(timeline, "CONDITION_START")
    verified_at = _event_times(timeline, "refresh_verification_completed")
    assert len(starts) == 2 and verified_at[0] <= starts[0] and verified_at[1] <= starts[1]
    assert not [kind for kind, _t, _p in timeline if kind == "BLACK"]


@pytest.mark.asyncio
async def test_same_rate_join_keeps_guard_without_redundant_refresh_request():
    _clock, timeline, _manager, _runtime, _conductor, _plan = await _run_main_path((90, 90))
    guards = _event_times(timeline, "FILTER_ISOLATION_GUARD_END")
    physical = _event_times(timeline, "physical_refresh_request")
    starts = _event_times(timeline, "CONDITION_START")

    assert len(guards) == 2
    assert len(physical) == 1
    assert guards[0] <= starts[1]


@pytest.mark.asyncio
async def test_timing_qc_visual_state_is_white_and_unmanaged_boundary_is_refused():
    _clock, _timeline, manager, runtime, conductor, main_plan = await _run_main_path()
    main_rows = [
        row for row in conductor._timing_qc_rows
        if row["interval_type"] == "refresh_stabilization"
    ]
    main_interval = next(
        item for item in _timed_sequence_intervals(main_plan)
        if item.interval_type == "refresh_stabilization"
    )
    main_current = conductor._current_interval_payload(
        main_interval,
        scheduled_start=0.0,
        scheduled_end=2.5,
        state="running",
    )
    assert main_rows and {row["visual_state"] for row in main_rows} == {"WHITE"}
    assert main_current["visual_state"] == "WHITE"

    # P10 (inventory cluster 6): the former legacy-blackout compatibility
    # boundary is removed. A boundary that is not refresh-managed stops the
    # Run before any marker, event or headset command of that boundary.
    legacy_plan = ProtocolExecutionPlan(
        run_id="unmanaged-boundary-refused",
        hypothesis_name="aliasing_nyquist_proof",
        blocks=main_plan.blocks,
        design={"refresh_reset_buffer_s": 2.5},
    )
    timeline: list = []
    legacy_runtime = RecordingRuntime(_clock, timeline)
    legacy_manager = RecordingManager()
    legacy_conductor = ProtocolConductor(
        legacy_manager,
        RecordingBoard(_clock, timeline),
        legacy_runtime,
        monotonic_clock=_clock.now,
        deadline_sleep=_clock.sleep,
    )
    legacy_conductor._plan = legacy_plan
    # D-122: an interval is rated only after the Run's timing QC levels are set (the
    # conductor's _run does this first); a Run without a purpose keeps the fixed levels.
    legacy_conductor._initialize_timing_qc(legacy_plan)
    legacy_interval = next(
        item for item in _timed_sequence_intervals(legacy_plan)
        if item.interval_type == "refresh_stabilization"
    )
    with pytest.raises(ProtocolExecutionError, match="unmanaged_refresh_boundary_refused"):
        await legacy_conductor._run_timed_refresh_stabilization(legacy_plan, legacy_interval)
    assert timeline == []
    assert legacy_manager.events == []
    assert legacy_conductor._timing_qc_rows == []


@pytest.mark.asyncio
async def test_main_like_96_epoch_path_satisfies_refresh_evidence_qc_contract():
    rates = (72, 80, 90, 120) * 24
    _clock, _timeline, manager, runtime, _conductor, _plan = await _run_main_path(rates)
    runtime_payload = {
        "quest_refresh_results": runtime.results,
        "events": [
            {"type": kind, "payload": payload}
            for kind, payload in manager.events
        ],
    }
    flags, metrics = _refresh_evidence(runtime_payload)

    assert [item["sequence_index"] for item in runtime.results] == list(range(96))
    assert len([
        1 for event in runtime_payload["events"]
        if event["type"] == "quest_refresh_upcoming_epoch_ready"
        and event["payload"].get("marker_pending") is False
    ]) == 96
    assert flags == {
        "requests_present": True,
        "webxr_completion_present": True,
        "adb_active_mode_present": True,
        "screenshots_present": True,
        "white_scene_restored": True,
        "readiness_before_retained_start": True,
        "no_post_start_operations": True,
        "retained_adherence_complete": True,
        "evidence_overlay_hidden_acknowledged": True,
        "epochs_without_evidence_overlay_hidden_ack": [],
        "retained_window_rule_current": True,
        "epochs_judged_by_an_older_retained_rule": [],
    }
    assert metrics["post_restoration_settling_s"] >= 2.5


def test_retained_adherence_qc_requires_all_96_adherent_nonaborting_results():
    results = [
        {
            "sequence_index": index,
            "retained_adherence_status": "adherent",
            "threshold_status": {"abort_run_requested": False},
        }
        for index in range(96)
    ]

    flags, _metrics = _refresh_evidence({"quest_refresh_results": results})
    assert flags["retained_adherence_complete"] is True

    results[12]["retained_adherence_status"] = "incomplete"
    flags, _metrics = _refresh_evidence({"quest_refresh_results": results})
    assert flags["retained_adherence_complete"] is False

    results[12]["retained_adherence_status"] = "adherent"
    results[12]["threshold_status"]["abort_run_requested"] = True
    flags, _metrics = _refresh_evidence({"quest_refresh_results": results})
    assert flags["retained_adherence_complete"] is False


def test_main_policy_is_explicit_operational_qc_not_nonformal_or_optical_authority():
    policy = policy_profile("experiment1_main_refresh_adherence")
    payload = policy.to_dict()
    assert payload["formal_acquisition_allowed"] is True
    assert payload["evidence_scope"] == "main_experiment_operational_qc"
    assert payload["independent_optical_measurement"] is False
    assert payload["scientific_endpoint_authority"] is False
    assert payload["hardware_approval_authority"] is False
    assert payload["requires_external_main_readiness"] is True


@pytest.mark.asyncio
async def test_main_coordinator_records_use_main_qc_wording_not_phase6b_wording():
    class Runner:
        def run(self, _args):
            return SimpleNamespace(stdout="", stderr="")

    class WebSockets:
        async def send_session(self, *_args, **_kwargs):
            return 0

        async def broadcast(self, *_args, **_kwargs):
            return None

    quest = QuestService(Runner())
    quest.set_emulator(True)
    coordinator = QuestRefreshCoordinator(
        quest_service=quest,
        vr_device=SimpleNamespace(state=SimpleNamespace(
            selected_mode=SimpleNamespace(value="emulator"), selection_revision=1
        )),
        ws_manager=WebSockets(),
        protocol_manager=SimpleNamespace(active_run=None),
    )
    try:
        request = await coordinator.begin_request(
            run_id="main-policy-wording",
            condition_id="main-000",
            sequence_index=0,
            requested_target_rate_hz=90,
            same_rate=False,
            policy_name="experiment1_main_refresh_adherence",
        )
        payload = request.to_dict()
        assert "MANIPULATION-ADHERENCE QC" in payload["operator_summary"]
        assert "NONFORMAL / PROVISIONAL" not in payload["operator_summary"]
        assert payload["formal_acquisition_allowed"] is True
        assert payload["independent_optical_measurement"] is False
    finally:
        await coordinator.shutdown()
