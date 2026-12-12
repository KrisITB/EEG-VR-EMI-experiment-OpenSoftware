"""A dead, slow or hanging dashboard WebSocket must not delay a conductor timing marker.

TV campaign Run 2 (2026-11-09): a browser tab on 192.168.0.233 died silently
and a status broadcast that waited for it made boundary 56's
REFRESH_STABILIZATION_START 3268 ms late. Since the human researcher's ruling of
2026-11-09 ``WSClientManager`` only enqueues (per-client queues and sender
tasks, ``tests/test_ws_outbound_queues.py``), so the conductor's status
broadcasts are safe between timing markers by design. This file checks that
end to end through the conductor, plus the operator-only (no VR) routing.

Clocks: the conductor runs on a hybrid clock -- virtual sleeps (so the guard
and epochs cost no real time) plus real elapsed time (so a real stalled send
would show up as marker lateness).

Superseded by the queue design (removed from this file, their behaviour is now
covered in tests/test_ws_outbound_queues.py): the per-socket lock and
``_send_text`` tests (no lock or inline send exists any more), the lock-wait
warning, the per-role rate-limit and close-on-drop tests, the slow-VR-socket
test, and the conductor's own queued-status sender tests (that sender was
removed: one mechanism, in the manager).
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from eeg.app_runtime.ws_manager import WSClientInfo, WSClientManager
from eeg.protocol_execution import ProtocolConductor, _timed_sequence_intervals
from tests.test_main_refresh_settling import (
    RecordingManager,
    RecordingRuntime,
    SemanticStub,
    _main_plan,
)

# Tier marks (pytest.ini has no tier2 marker; Tier 2 is everything not marked
# hardware/slow/milestone/tier3): the dead-tab conductor runs wait for real
# stall bounds and carry no tier mark (Tier 2); the rest are tier1.
tier1 = pytest.mark.tier1

#: REFRESH_STABILIZATION_START within 50 ms of the guard end. Measured lag is
#: pure Python between two marker pushes (about 0.1 ms here), so 50 ms is a
#: large margin for a loaded host, and still 6x below one 0.3 s stall bound.
TRANSITION_BOUND_S = 0.050
STALL_S = 0.300


class DeadSocket:
    """A browser tab that died silently: send_text never completes."""

    def __init__(self, host: str = "192.168.0.233") -> None:
        self.client = SimpleNamespace(host=host, port=50123)
        self.closed_with: list = []

    async def send_text(self, _message: str) -> None:
        await asyncio.Event().wait()

    async def close(self, code: int = 1000, reason=None) -> None:
        self.closed_with.append(code)


class SlowSocket(DeadSocket):
    """Alive, but each send takes 0.6 s (longer than the 0.3 s stall bound here)."""

    async def send_text(self, _message: str) -> None:
        await asyncio.sleep(0.6)


class AcceptThenHangSocket(DeadSocket):
    def __init__(self) -> None:
        super().__init__()
        self.sent = 0

    async def send_text(self, _message: str) -> None:
        self.sent += 1
        if self.sent > 1:
            await asyncio.Event().wait()


class HealthySocket:
    def __init__(self) -> None:
        self.client = SimpleNamespace(host="127.0.0.1", port=50125)
        self.messages: list[str] = []

    async def send_text(self, message: str) -> None:
        self.messages.append(message)


class HybridClock:
    """Virtual sleeps plus real elapsed time (see the module docstring)."""

    def __init__(self) -> None:
        self.offset = 0.0
        self.start = time.monotonic()

    @property
    def value(self) -> float:
        return self.now()

    def now(self) -> float:
        return self.offset + (time.monotonic() - self.start)

    async def sleep(self, duration_s: float) -> None:
        self.offset += max(0.0, float(duration_s))
        await asyncio.sleep(0)


class DyingTabBoard:
    """Push markers; when ``die_on`` is pushed, a bad dashboard tab joins right then."""

    def __init__(self, clock, timeline, ws_manager, die_on: str, factory=DeadSocket) -> None:
        self.clock, self.timeline, self.ws_manager = clock, timeline, ws_manager
        self.die_on, self.factory = die_on, factory

    def push_marker(self, marker: str) -> float:
        marker_type, raw = marker.split(":", 1)
        ts = self.clock.now()
        self.timeline.append((marker_type, ts, json.loads(raw)))
        if marker_type == self.die_on:
            self.ws_manager._attach(self.factory(), WSClientInfo(role="ui"))
        return ts


class WsRuntime(RecordingRuntime):
    """The protocol bridge's broadcast paths over a real WSClientManager."""

    def __init__(self, clock, timeline, ws_manager) -> None:
        super().__init__(clock, timeline)
        self.ws_manager = ws_manager

    async def broadcast_event(self, message: dict) -> None:
        await self.ws_manager.broadcast(json.dumps(message, default=str))

    async def broadcast_operator_event(self, message: dict) -> None:
        await self.ws_manager.broadcast(
            json.dumps(message, default=str), exclude_roles=("vr",),
            **({"kind": "status", "key": "protocol_status"}
               if message.get("type") == "protocol_status" else {}),
        )


async def _run_with_bad_tab(die_on: str, factory=DeadSocket):
    clock = HybridClock()
    timeline: list = []
    ws_manager = WSClientManager(send_timeout_s=STALL_S)
    healthy = HealthySocket()
    assert await ws_manager.add(healthy)
    runtime = WsRuntime(clock, timeline, ws_manager)
    conductor = ProtocolConductor(
        RecordingManager(), DyingTabBoard(clock, timeline, ws_manager, die_on, factory), runtime,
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
    plan = _main_plan((72, 90, 90))
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    for interval in _timed_sequence_intervals(plan):
        await conductor._run_timed_interval(plan, interval)
    await asyncio.sleep(STALL_S + 0.4)  # let every bad tab hit its stall bound
    clients = set(ws_manager.clients)
    await ws_manager.shutdown()
    return timeline, healthy, clients


def _times(timeline, kind):
    return [ts for name, ts, _p in timeline if name == kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [DeadSocket, SlowSocket, AcceptThenHangSocket])
async def test_bad_tab_at_guard_end_does_not_delay_stabilization_start(factory):
    timeline, healthy, clients = await _run_with_bad_tab("FILTER_ISOLATION_GUARD_END", factory)
    guard_ends = _times(timeline, "FILTER_ISOLATION_GUARD_END")
    stab_starts = _times(timeline, "REFRESH_STABILIZATION_START")
    assert len(stab_starts) == 2
    for guard_end, stab_start in zip(guard_ends, stab_starts):
        lag = stab_start - guard_end
        assert 0.0 <= lag < TRANSITION_BOUND_S, (
            f"REFRESH_STABILIZATION_START left {lag * 1000:.1f} ms after the guard end"
        )
    # A bad tab with a send stuck past its stall bound was dropped (an
    # accept-then-hang tab that joined at the last guard end may have nothing
    # left to send, so it is not stalled); the healthy one kept receiving.
    assert healthy in clients
    if factory is not AcceptThenHangSocket:
        assert clients == {healthy}
    assert any(json.loads(m).get("type") == "protocol_status" for m in healthy.messages)


@pytest.mark.asyncio
async def test_dead_tab_at_any_marker_does_not_delay_the_next_marker():
    """CONDITION_END -> GUARD_START, STAB_END -> CONDITION_START, GUARD_START -> GUARD_END."""

    for die_on, next_marker in (
        ("CONDITION_END", "FILTER_ISOLATION_GUARD_START"),
        ("REFRESH_STABILIZATION_END", "CONDITION_START"),
        ("FILTER_ISOLATION_GUARD_START", "FILTER_ISOLATION_GUARD_END"),
    ):
        timeline, _healthy, _clients = await _run_with_bad_tab(die_on)
        names = [name for name, _t, _p in timeline]
        for index, name in enumerate(names):
            if name != die_on:
                continue
            following = next(
                (ts for n, ts, _p in timeline[index + 1:] if n == next_marker), None
            )
            if following is None:
                continue
            planned = 1.55 if die_on == "FILTER_ISOLATION_GUARD_START" else 0.0
            lag = following - timeline[index][1] - planned
            assert lag < TRANSITION_BOUND_S, (
                f"{next_marker} left {lag * 1000:.1f} ms late after a tab died at {die_on}"
            )


def _conductor_over(ws_manager):
    clock = HybridClock()
    timeline: list = []
    return ProtocolConductor(
        RecordingManager(), DyingTabBoard(clock, timeline, ws_manager, "none"),
        WsRuntime(clock, timeline, ws_manager),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )


@tier1
@pytest.mark.asyncio
async def test_status_message_content_is_taken_at_the_call():
    ws_manager = WSClientManager(send_timeout_s=STALL_S)
    healthy = HealthySocket()
    assert await ws_manager.add(healthy)
    conductor = _conductor_over(ws_manager)
    for event in ("first", "second", "third"):
        conductor._status = conductor._status_patch(last_event=event)
        await conductor._broadcast_status()
        conductor._status = conductor._status_patch(last_event="changed_after_the_call")
        await asyncio.sleep(0)  # the healthy sender sends it
    await ws_manager.drain()
    await ws_manager.shutdown()
    sent = [json.loads(m)["conductor"]["last_event"] for m in healthy.messages]
    assert sent == ["first", "second", "third"]


@tier1
@pytest.mark.asyncio
async def test_conductor_status_and_screenshot_traffic_skip_the_vr_socket():
    """The VR page never reads protocol_status or run_screenshot."""

    ws_manager = WSClientManager(send_timeout_s=STALL_S)
    ui, vr = HealthySocket(), HealthySocket()
    assert await ws_manager.add(ui) and await ws_manager.add(vr)
    await ws_manager.register(ui, role="ui")
    await ws_manager.register(vr, role="vr")
    conductor = _conductor_over(ws_manager)
    await conductor._broadcast_status()
    await asyncio.sleep(0)
    await conductor._send_broadcast({"type": "run_screenshot", "run_id": "r"})
    await asyncio.sleep(0)
    await conductor._broadcast_status()
    await ws_manager.drain()
    await ws_manager.shutdown()
    assert [json.loads(m)["type"] for m in ui.messages] == [
        "protocol_status", "run_screenshot", "protocol_status",
    ]
    assert vr.messages == []


@tier1
def test_the_app_runtime_operator_broadcast_excludes_vr():
    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime

    async def exercise():
        manager = WSClientManager(send_timeout_s=0.2)
        ui, vr = HealthySocket(), HealthySocket()
        assert await manager.add(ui) and await manager.add(vr)
        await manager.register(ui, role="ui")
        await manager.register(vr, role="vr")
        runtime = AppProtocolRuntime.__new__(AppProtocolRuntime)
        runtime.ws_manager = manager
        await runtime.broadcast_operator_event({"type": "protocol_status"})
        await runtime.broadcast_event({"type": "other"})
        await manager.drain()
        await manager.shutdown()
        return [json.loads(m)["type"] for m in ui.messages], [json.loads(m)["type"] for m in vr.messages]

    assert asyncio.run(exercise()) == (["protocol_status", "other"], ["other"])


def test_8f3fd7ef_f1_slow_but_live_vr_socket_still_gets_its_condition_in_order():
    """Kept from 8f3fd7ef (eeg-review F1) as a regression test for the queue design:
    0.6 s per send, a status broadcast in flight, then the VR condition command."""

    class SlowVr(HealthySocket):
        async def send_text(self, message: str) -> None:
            await asyncio.sleep(0.6)
            self.messages.append(message)

    async def exercise():
        manager = WSClientManager(send_timeout_s=1.0)
        vr = SlowVr()
        assert await manager.add(vr)
        await manager.register(vr, role="vr", session_id="run-1")
        status = asyncio.create_task(manager.broadcast("status"))
        await asyncio.sleep(0.05)  # the status send is in flight (0.6 s)
        sent = await manager.send_session("run-1", "condition", role="vr")
        await status
        assert await manager.drain(timeout_s=3.0)
        result = (sent, vr in manager.clients, vr.messages)
        await manager.shutdown()
        return result

    assert asyncio.run(exercise()) == (1, True, ["status", "condition"])


class _UnreachedRuntime(RecordingRuntime):
    def __init__(self, clock, timeline, which: str) -> None:
        super().__init__(clock, timeline)
        self.which = which

    async def show_vr_evidence_overlay(self, run_id, overlay):
        await super().show_vr_evidence_overlay(run_id, overlay)
        return 0 if self.which == "overlay" else 1

    async def restore_vr_pure_white(self, run_id, **kwargs):
        await super().restore_vr_pure_white(run_id, **kwargs)
        return 0 if self.which == "restore" else 1


@tier1
@pytest.mark.asyncio
@pytest.mark.parametrize("which,command", [
    ("overlay", "protocol_evidence_overlay_show"),
    ("restore", "protocol_evidence_overlay_hide"),
])
async def test_boundary_overlay_command_reaching_no_vr_client_fails_closed(which, command):
    """eeg-review re-check F2: a lost overlay hide must never run into an epoch."""
    from eeg.protocol_execution import ProtocolExecutionError
    from tests.test_main_refresh_settling import RecordingBoard, VirtualClock

    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    conductor = ProtocolConductor(
        manager, RecordingBoard(clock, timeline), _UnreachedRuntime(clock, timeline, which),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()
    plan = _main_plan((72, 90))
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    with pytest.raises(ProtocolExecutionError, match=rf"{command}.*reload the headset page"):
        for interval in _timed_sequence_intervals(plan):
            await conductor._run_timed_interval(plan, interval)
    failed = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_failed"]
    assert failed and failed[-1]["failure"]["reason"] == "vr_command_reached_no_client"
    assert not any(name == "CONDITION_START" for name, _t, _p in timeline)


class _PendingRuntime(RecordingRuntime):
    """The headset socket is backed up: the overlay hide is queued, not yet sent."""

    def __init__(self, clock, timeline, pending: bool) -> None:
        super().__init__(clock, timeline)
        self.pending = pending

    def vr_command_pending(self, _run_id: str) -> bool:
        return self.pending


@tier1
@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [True, False])
async def test_overlay_hide_still_queued_at_settling_fails_the_boundary_closed(pending):
    """E1: the old 'written out before settling' guarantee, without awaiting a send."""
    from eeg.protocol_execution import ProtocolExecutionError
    from tests.test_main_refresh_settling import RecordingBoard, VirtualClock

    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    conductor = ProtocolConductor(
        manager, RecordingBoard(clock, timeline), _PendingRuntime(clock, timeline, pending),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()
    plan = _main_plan((72, 90))
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)

    async def run_all():
        for interval in _timed_sequence_intervals(plan):
            await conductor._run_timed_interval(plan, interval)

    if pending:
        with pytest.raises(ProtocolExecutionError, match="reload the headset page"):
            await run_all()
        failed = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_failed"]
        assert failed[-1]["failure"]["reason"] == "vr_command_not_sent_within_settling"
        from eeg.acquisition.compact_boundary import BoundaryStep

        assert failed[-1]["failure_step"] == BoundaryStep.POST_RESTORATION_SETTLED.value
        assert not any(name == "CONDITION_START" for name, _t, _p in timeline)
    else:
        await run_all()
        assert sum(name == "CONDITION_START" for name, _t, _p in timeline) == 2


@tier1
@pytest.mark.asyncio
async def test_a_failing_status_broadcast_is_logged_not_raised_into_the_sequence(caplog):
    """S6: serialising/queuing a status message must never abort the timed sequence."""

    class Exploding(RecordingRuntime):
        async def broadcast_operator_event(self, _message):
            raise TypeError("not JSON serializable")

    from tests.test_main_refresh_settling import VirtualClock

    clock = VirtualClock()
    conductor = ProtocolConductor(
        RecordingManager(), DyingTabBoard(clock, [], None, "none"), Exploding(clock, []),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    caplog.set_level("ERROR")
    await conductor._broadcast_status()
    assert any("status broadcast failed" in r.getMessage() for r in caplog.records)


class _RealWsRuntime(RecordingRuntime):
    """Overlay show/hide go through a real WSClientManager to a headset socket
    that hangs; the restore returns only after a real 0.2 s (the screenshot and
    settling time, scaled), so the 0.05 s stall drop happens inside settling."""

    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime as _Bridge

    vr_command_pending = _Bridge.vr_command_pending
    vr_command_delivery = getattr(_Bridge, "vr_command_delivery", None)
    begin_vr_command_scope = getattr(_Bridge, "begin_vr_command_scope", None)

    def __init__(self, clock, timeline, ws_manager, run_id) -> None:
        super().__init__(clock, timeline)
        self.ws_manager = ws_manager
        self.run_id = run_id

    async def show_vr_evidence_overlay(self, run_id, overlay):
        await super().show_vr_evidence_overlay(run_id, overlay)
        return await self.ws_manager.send_session(run_id, "overlay-show", role="vr")

    async def restore_vr_pure_white(self, run_id, **kwargs):
        await super().restore_vr_pure_white(run_id, **kwargs)
        sent = await self.ws_manager.send_session(run_id, "overlay-hide", role="vr")
        await asyncio.sleep(0.2)
        return sent


@tier1
@pytest.mark.asyncio
async def test_headset_dropped_during_settling_fails_the_boundary_closed_end_to_end():
    """R1 / R2-1 through the conductor and the real manager."""
    from eeg.acquisition.compact_boundary import BoundaryStep
    from eeg.protocol_execution import ProtocolExecutionError
    from tests.test_main_refresh_settling import RecordingBoard, VirtualClock

    class HungVr(HealthySocket):
        async def send_text(self, _m):
            await asyncio.sleep(3600)

    plan = _main_plan((72, 90))
    ws_manager = WSClientManager(vr_stall_s=0.05, dashboard_stall_s=5.0)
    vr = HungVr()
    assert await ws_manager.add(vr)
    await ws_manager.register(vr, role="vr", session_id=plan.run_id)
    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    runtime = _RealWsRuntime(clock, timeline, ws_manager, plan.run_id)
    conductor = ProtocolConductor(
        manager, RecordingBoard(clock, timeline), runtime,
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    try:
        with pytest.raises(ProtocolExecutionError, match="reload the headset page"):
            for interval in _timed_sequence_intervals(plan):
                await conductor._run_timed_interval(plan, interval)
        assert not ws_manager.is_registered(vr)  # dropped inside settling
    finally:
        await ws_manager.shutdown()
    failed = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_failed"]
    assert failed[-1]["failure_step"] == BoundaryStep.POST_RESTORATION_SETTLED.value
    assert failed[-1]["failure"]["reason"] == "vr_headset_dropped_with_unwritten_command"
    assert failed[-1]["failure"]["discarded_at_drop"] >= 1
    assert not any(name == "CONDITION_START" for name, _t, _p in timeline)


@tier1
@pytest.mark.asyncio
async def test_status_broadcast_failures_log_a_traceback_once_then_rate_limit(caplog):
    """R2: exc_info on the first failure; the rest are counted, not logged each time."""

    class Exploding(RecordingRuntime):
        async def broadcast_operator_event(self, _message):
            raise TypeError("not JSON serializable")

    from tests.test_main_refresh_settling import VirtualClock

    clock = VirtualClock()
    conductor = ProtocolConductor(
        RecordingManager(), DyingTabBoard(clock, [], None, "none"), Exploding(clock, []),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    caplog.set_level("DEBUG")
    for _ in range(5):
        await conductor._broadcast_status()
    records = [r for r in caplog.records if "status broadcast failed" in r.getMessage()]
    assert len(records) == 1 and records[0].exc_info is not None


async def _attempt(ws_manager, plan, *, begin_scope: bool):
    """One attempt of the Run slot ``plan.run_id`` through the real manager."""
    from tests.test_main_refresh_settling import RecordingBoard, VirtualClock

    clock = VirtualClock()
    timeline: list = []
    manager = RecordingManager()
    conductor = ProtocolConductor(
        manager, RecordingBoard(clock, timeline),
        _RealWsRuntime(clock, timeline, ws_manager, plan.run_id),
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    if begin_scope:  # what _run() does first, before any headset command
        begin = getattr(conductor, "_begin_vr_command_scope", None)
        if callable(begin):
            begin(plan)
    error = None
    try:
        for interval in _timed_sequence_intervals(plan):
            await conductor._run_timed_interval(plan, interval)
    except Exception as exc:  # noqa: BLE001 - the test inspects it
        error = exc
    return error, manager, timeline


class _HungVr(HealthySocket):
    async def send_text(self, _m):
        await asyncio.sleep(3600)


@tier1
@pytest.mark.asyncio
async def test_a_healthy_headset_passes_every_boundary_end_to_end():
    """R3-3: the healthy path through the conductor and the real manager."""
    plan = _main_plan((72, 90))
    ws_manager = WSClientManager(vr_stall_s=0.05, dashboard_stall_s=5.0)
    vr = HealthySocket()
    assert await ws_manager.add(vr)
    await ws_manager.register(vr, role="vr", session_id=plan.run_id)
    try:
        error, _manager, timeline = await _attempt(ws_manager, plan, begin_scope=True)
        pending = ws_manager.command_pending(plan.run_id)
    finally:
        await ws_manager.shutdown()
    assert error is None
    assert sum(name == "CONDITION_START" for name, _t, _p in timeline) == 2
    assert pending is False and "overlay-hide" in vr.messages


@tier1
@pytest.mark.asyncio
async def test_a_retry_of_the_same_run_slot_after_a_headset_drop_is_not_false_aborted():
    """R3-1: attempt 1 dropped with an unwritten command; attempt 2 of the SAME
    run_id (slot), same server process, healthy page: its boundaries pass."""
    plan = _main_plan((72, 90))
    ws_manager = WSClientManager(vr_stall_s=0.05, dashboard_stall_s=5.0)
    hung = _HungVr()
    assert await ws_manager.add(hung)
    await ws_manager.register(hung, role="vr", session_id=plan.run_id)
    try:
        error1, manager1, _t1 = await _attempt(ws_manager, plan, begin_scope=True)
        await ws_manager.remove(hung)  # the old page's socket closes
        healthy = HealthySocket()
        assert await ws_manager.add(healthy)
        await ws_manager.register(healthy, role="vr", session_id=plan.run_id)
        error2, manager2, timeline2 = await _attempt(ws_manager, plan, begin_scope=True)
    finally:
        await ws_manager.shutdown()
    failed1 = [p for k, p in manager1.events if k == "quest_refresh_upcoming_epoch_failed"]
    assert error1 is not None
    assert failed1[-1]["failure"]["reason"] == "vr_headset_dropped_with_unwritten_command"
    assert error2 is None, f"attempt 2 was false-aborted: {error2}"
    assert not [p for k, p in manager2.events if k == "quest_refresh_upcoming_epoch_failed"]
    assert sum(name == "CONDITION_START" for name, _t, _p in timeline2) == 2


@tier1
def test_run_begins_the_headset_command_scope_before_any_headset_command():
    """The scope reset is the first thing _run() does after timing QC, before PROTOCOL_START."""
    import inspect

    source = inspect.getsource(ProtocolConductor._run)
    begin = source.index("self._begin_vr_command_scope(plan)")
    assert begin < source.index("self.runtime.")
    assert begin < source.index("PROTOCOL_START")
    block = inspect.getsource(ProtocolConductor._run_block)
    assert block.index("self._begin_vr_command_scope(plan)") < block.index("_run_timed_stimulus")
