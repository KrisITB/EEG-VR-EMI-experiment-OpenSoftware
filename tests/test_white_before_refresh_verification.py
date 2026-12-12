"""The protocol page is WHITE before the first refresh verification of a Run.

Real-Quest evidence (7 Nov 2026, technical-validation Run 1, attempt 11): the
protocol page starts BLACK (``static/vr.html``, protocol mode) and the pre-
baseline blackout leaves it BLACK, so the first refresh verification -- which
requires ``scene_visual_state == "WHITE"`` -- failed at the initial-condition
preparation every time. The conductor must command WHITE, wait (bounded) for
the page's own acknowledgement that WHITE is applied, and only then push the
boundary marker naming WHITE and request the refresh verification. A page that
never acknowledges aborts cleanly with no verification attempted.
"""

from __future__ import annotations

import dataclasses
import json
import pytest

from eeg.protocol_execution import ProtocolExecutionError, _timed_sequence_intervals
from tests.test_main_refresh_settling import (
    RecordingBoard,
    RecordingManager,
    RecordingRuntime,
    SemanticStub,
    VirtualClock,
    _main_plan,
)
from eeg.protocol_execution import ProtocolConductor


class PageStubRuntime(RecordingRuntime):
    """A protocol page that starts BLACK and only shows what it is told."""

    def __init__(self, clock, timeline, *, acks: bool = True, ack_state: str | None = None) -> None:
        super().__init__(clock, timeline)
        self.page_scene = "BLACK"
        self.acks = acks
        self.ack_state = ack_state
        self.visual_only_commands: list[dict] = []
        self.scene_seen_by_verification: list[str] = []
        self.full_condition_rates: list[int] = []

    async def send_vr_black(self, _run_id: str, *, reason: str) -> int:
        self.page_scene = "BLACK"
        return await super().send_vr_black(_run_id, reason=reason)

    async def send_vr_condition(self, _run_id, block, _plan) -> int:
        # The full condition command lets the page request a rate itself unless
        # the refresh path manages it; record that it was used.
        self.full_condition_rates.append(int(block.rate_hz))
        self.page_scene = str(block.visual_state)
        return await super().send_vr_condition(_run_id, block, _plan)

    async def send_vr_visual_state(self, _run_id, block, _plan) -> int:
        self.visual_only_commands.append({"sequence_index": block.index, "visual_state": block.visual_state})
        self._record("WHITE_VISUAL_ONLY", sequence_index=block.index)
        if self.acks:
            self.page_scene = str(block.visual_state)
        return 1

    async def wait_for_vr_ack(self, _run_id, condition_id, _timeout):
        if not self.acks:
            return None
        self._record("visual_ack", condition_id=condition_id)
        return {
            "type": "protocol_visual_applied.v1",
            "ack_semantics": "visual_state_applied_only",
            "condition_id": condition_id,
            "visual_state": self.ack_state or self.page_scene,
            # G6: the page reports the evidence panel state it holds.
            "evidence_overlay_visible": getattr(self, "overlay_visible", False),
        }

    async def prepare_quest_refresh(self, _run_id, block, *, same_rate, policy_name):
        self.scene_seen_by_verification.append(self.page_scene)
        result = await super().prepare_quest_refresh(
            _run_id, block, same_rate=same_rate, policy_name=policy_name
        )
        if self.page_scene != "WHITE":
            result["verification_status"] = "invalid"
            result["invalidation_reasons"] = ["scene_visual_state_precondition_failed"]
        return result


async def _run(runtime_kwargs: dict | None = None, *, ack_timeout_s: float = 0.2):
    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    runtime = PageStubRuntime(clock, timeline, **(runtime_kwargs or {}))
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
    plan = dataclasses.replace(_main_plan((72, 90)), ack_timeout_s=ack_timeout_s)
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    # The pre-baseline blackout leaves the page BLACK before the first epoch.
    await runtime.send_vr_black(plan.run_id, reason="pre_baseline")
    error = None
    try:
        for interval in _timed_sequence_intervals(plan):
            await conductor._run_timed_interval(plan, interval)
    except ProtocolExecutionError as exc:
        error = exc
    return timeline, runtime, error


def _kinds(timeline) -> list[str]:
    return [kind for kind, _time, _payload in timeline]


@pytest.mark.asyncio
async def test_page_starting_black_is_made_white_and_acked_before_first_verification():
    timeline, runtime, error = await _run()
    assert error is None
    kinds = _kinds(timeline)
    white = kinds.index("WHITE_VISUAL_ONLY")
    first_ack = kinds.index("visual_ack")
    marker = kinds.index("INITIAL_CONDITION_PREPARATION_START")
    verification = kinds.index("refresh_verification_completed")
    # Order: WHITE commanded -> page acknowledges WHITE -> marker naming WHITE
    # -> refresh verification.
    assert white < first_ack < marker < verification
    marker_payload = timeline[marker][2]
    assert marker_payload["visual_state"] == "WHITE"
    # The verification of every boundary saw the page's own WHITE.
    assert runtime.scene_seen_by_verification == ["WHITE", "WHITE"]
    # Only the initial preparation needed the visual-only WHITE command.
    assert runtime.visual_only_commands == [{"sequence_index": 0, "visual_state": "WHITE"}]


@pytest.mark.asyncio
async def test_page_that_never_acks_white_aborts_before_any_verification():
    timeline, runtime, error = await _run({"acks": False})
    assert error is not None
    assert "vr_white_ack_timeout_before_refresh_verification" in str(error)
    kinds = _kinds(timeline)
    assert "refresh_verification_completed" not in kinds
    assert "physical_refresh_request" not in kinds
    assert runtime.scene_seen_by_verification == []
    # No marker names WHITE while the screen is not WHITE.
    assert "INITIAL_CONDITION_PREPARATION_START" not in kinds


@pytest.mark.asyncio
async def test_page_acknowledging_a_different_state_aborts_before_verification():
    timeline, runtime, error = await _run({"ack_state": "BLACK"})
    assert error is not None
    assert "vr_white_ack_state_mismatch_before_refresh_verification" in str(error)
    assert runtime.scene_seen_by_verification == []
    assert "INITIAL_CONDITION_PREPARATION_START" not in _kinds(timeline)


# --- Bridge: the visual-only command never lets the page request a rate ----


class _FakeWsManager:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_session(self, _run_id, message, role="vr"):
        self.sent.append(json.loads(message))
        return 1


class _FakeQuest:
    is_emulator_enabled = True

    def __init__(self) -> None:
        self.conditions: list[dict] = []
        self.acks: list[dict] = []

    def update_emulator_condition(self, **kwargs):
        self.conditions.append(kwargs)

    def emulator_protocol_condition_ack(self, **kwargs):
        self.acks.append(kwargs)
        return None


@pytest.mark.asyncio
async def test_bridge_visual_only_command_marks_refresh_managed_and_applies_no_rate():
    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime

    plan = _main_plan((72, 90))
    block = plan.blocks[0]
    bridge = AppProtocolRuntime.__new__(AppProtocolRuntime)
    bridge.ws_manager = _FakeWsManager()
    bridge.quest = _FakeQuest()
    bridge.ack_router = None
    bridge.refresh_coordinator = None
    bridge.synthetic_display_adapter = None

    await bridge.send_vr_visual_state(plan.run_id, block, plan)

    message = bridge.ws_manager.sent[-1]
    assert message["type"] == "protocol_condition"
    assert message["refresh_managed"] is True
    assert message["visual_only"] is True
    assert message["condition"]["visual_state"] == "WHITE"
    assert bridge.quest.conditions[-1]["rate_hz"] is None
    assert bridge.quest.acks[-1]["apply_rate"] is False


# --- Review fix-forward (PR #574): retry classification, fail-closed command,
# --- and a non-fatal client-version log on registration ---------------------


class NoWhiteOnlyCommandRuntime(PageStubRuntime):
    """A runtime that has only the full condition command, no WHITE-only one."""

    send_vr_visual_state = None


@pytest.mark.asyncio
async def test_runtime_without_white_only_command_refuses_before_any_verification():
    clock = VirtualClock()
    timeline: list = []
    runtime = NoWhiteOnlyCommandRuntime(clock, timeline)
    conductor = ProtocolConductor(
        RecordingManager(), RecordingBoard(clock, timeline), runtime,
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()
    plan = dataclasses.replace(_main_plan((72, 90)), ack_timeout_s=0.2)
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    with pytest.raises(ProtocolExecutionError) as caught:
        for interval in _timed_sequence_intervals(plan):
            await conductor._run_timed_interval(plan, interval)
    assert "vr_white_only_command_unavailable_before_refresh_verification" in str(caught.value)
    # It never fell back to the full condition command (which lets the page
    # request a rate itself), and nothing was verified or marked WHITE.
    assert runtime.full_condition_rates == []
    kinds = _kinds(timeline)
    assert "refresh_verification_completed" not in kinds
    assert "INITIAL_CONDITION_PREPARATION_START" not in kinds


def _abort_texts() -> dict[str, str]:
    """The exact abort texts the conductor raises before the first verification."""

    import asyncio

    async def collect() -> dict[str, str]:
        texts = {}
        for key, kwargs in (
            ("timeout", {"acks": False}),
            ("mismatch", {"ack_state": "BLACK"}),
        ):
            _timeline, _runtime, error = await _run(kwargs)
            texts[key] = str(error)
        return texts

    texts = asyncio.run(collect())
    texts["required"] = (
        "vr_white_required_before_refresh_verification: c0 names visual state BLACK, "
        "the refresh verification requires WHITE"
    )
    texts["unavailable"] = (
        "vr_white_only_command_unavailable_before_refresh_verification: the runtime has "
        "no WHITE-only command for c0; no refresh verification was requested"
    )
    return texts


def test_white_ack_timeout_is_retried_as_the_existing_vr_ack_timeout_cause():
    # D-113 (f): a VR acknowledgement timeout is retryable; the WHITE ack
    # timeout before the first verification is the same physical fault.
    from eeg.campaign_auto_retry import VR_ACK_TIMEOUT, classify_retry_cause

    text = _abort_texts()["timeout"]
    assert text.startswith("vr_white_ack_timeout_before_refresh_verification")
    assert classify_retry_cause("run_aborted", text) == VR_ACK_TIMEOUT
    # The existing VR ack timeout texts are unchanged.
    assert classify_retry_cause("run_aborted", "VR visual ACK timed out for c0") == VR_ACK_TIMEOUT
    assert classify_retry_cause("run_aborted", "VR ACK timed out for c0") == VR_ACK_TIMEOUT


@pytest.mark.parametrize("key", ["required", "mismatch", "unavailable"])
def test_other_white_aborts_still_need_a_person(key):
    from eeg.campaign_auto_retry import classify_retry_cause

    text = _abort_texts()[key]
    assert classify_retry_cause("run_aborted", text) is None


def test_synthetic_runtime_has_a_white_only_command():
    from eeg.testing.synthetic_runtime import SyntheticProtocolRuntime

    assert callable(getattr(SyntheticProtocolRuntime, "send_vr_visual_state", None))


def test_client_version_check_failure_never_breaks_page_registration(monkeypatch, caplog):
    import eeg.routes_ws as routes_ws

    def boom(_register):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(routes_ws, "refresh_evidence_client_version_status", boom)
    with caplog.at_level("ERROR", logger="eeg-vr-emi"):
        assert routes_ws._log_refresh_evidence_client_version({"role": "vr"}) is None
    assert any("refresh-evidence client version" in r.getMessage() for r in caplog.records)
    # A well-formed registration still returns its status.
    monkeypatch.setattr(routes_ws, "refresh_evidence_client_version_status", lambda _r: "current")
    assert routes_ws._log_refresh_evidence_client_version({"role": "vr"}) == "current"
