"""No acquisition, timing or protocol step ever awaits a UI send (2026-11-09 ruling).

The human researcher: "main priority is data collection and experiment
progression ... protecting the system by design". TV campaign Runs 1-2: a dead
dashboard tab delayed REFRESH_STABILIZATION_START by 3268 ms, stalled the EEG
stream reader 1.035 s and opened a 2.96 s gap in the headset evidence re-broadcast.

``WSClientManager`` now gives every socket its own bounded outbound queues and
sender task; ``broadcast``/``send_session`` only enqueue. These tests cover:
(1) dead / slow (0.6 s per send) / accept-then-hang dashboards do not delay the
conductor's stabilization start, an EEG stream read, or a headset-evidence
re-broadcast loop by more than 50 ms; (2) queue policies: frames drop-oldest,
status coalesced, events bounded, no-progress client disconnected after its
bound; (3) a slow-but-alive VR socket gets every command in order and stays
registered; (4) a dashboard stall never affects the VR queue; (5) a dead
socket's queue is bounded; (6) remove()/shutdown() leave no task behind.

Real time is used only where a real stalled send is the thing under test; the
stall bounds are set to 0.05-0.3 s so each test stays well under a second of
mostly-idle waiting. Margins are stated per test.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from eeg.app_runtime import EEGStreamService
from eeg.app_runtime.ws_manager import WSClientInfo, WSClientManager

#: The requested bound for anything on the acquisition/timing path.
PATH_BOUND_S = 0.050

tier1 = pytest.mark.tier1


class Dead:
    """A tab that died silently: send_text never completes."""

    def __init__(self, host="192.168.0.233"):
        self.client = SimpleNamespace(host=host, port=50001)
        self.closed_with: list = []

    async def send_text(self, _m):
        await asyncio.Event().wait()

    async def close(self, code=1000, reason=None):
        self.closed_with.append(code)


class Slow(Dead):
    def __init__(self, delay_s, host="192.168.0.10"):
        super().__init__(host)
        self.delay_s = delay_s
        self.messages: list[str] = []

    async def send_text(self, m):
        await asyncio.sleep(self.delay_s)
        self.messages.append(m)


class AcceptThenHang(Dead):
    def __init__(self, host="192.168.0.11"):
        super().__init__(host)
        self.messages: list[str] = []

    async def send_text(self, m):
        if self.messages:
            await asyncio.Event().wait()
        self.messages.append(m)


class Healthy(Dead):
    def __init__(self, host="127.0.0.1"):
        super().__init__(host)
        self.messages: list[str] = []

    async def send_text(self, m):
        self.messages.append(m)


class Gated(Healthy):
    """Each send waits until the gate opens (a paused but live socket)."""

    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()

    async def send_text(self, m):
        await self.gate.wait()
        self.messages.append(m)


async def _manager_with(*sockets_roles, **kwargs) -> WSClientManager:
    manager = WSClientManager(**kwargs)
    for sock, role, session in sockets_roles:
        assert await manager.add(sock)
        await manager.register(sock, role=role, session_id=session)
    return manager


async def _shutdown(manager) -> None:
    shutdown = getattr(manager, "shutdown", None)
    if callable(shutdown):
        await shutdown()


# --------------------------------------------------------------------------- #
# (1) the timing / acquisition path never waits for a socket
# --------------------------------------------------------------------------- #


@tier1
def test_broadcast_and_send_session_return_at_once_whatever_the_dashboards_do():
    """Each call < 50 ms with dead, 0.6 s-per-send and accept-then-hang dashboards."""

    async def exercise():
        vr = Healthy("192.168.0.50")
        manager = await _manager_with(
            (Dead(), "ui", None), (Slow(0.6), "ui", None), (AcceptThenHang(), "ui", None),
            (vr, "vr", "run-1"), send_timeout_s=1.0,
        )
        durations = []
        for i in range(5):
            started = time.monotonic()
            await manager.broadcast(json.dumps({"type": "eeg", "i": i}))
            await manager.send_session("run-1", f"cmd-{i}", role="vr")
            durations.append(time.monotonic() - started)
        await _shutdown(manager)
        return durations

    durations = asyncio.run(exercise())
    assert max(durations) < PATH_BOUND_S, durations


class _TimedChunkBoard:
    """Feeds chunks; records the time of every stream read; ends the loop when empty."""

    def __init__(self, chunks, manager_ref):
        self.chunks = list(chunks)
        self.read_times: list[float] = []
        self.manager_ref = manager_ref

    def get_board_data(self):
        self.read_times.append(time.monotonic())
        if not self.chunks:
            self.manager_ref[0].is_streaming = False
            return np.zeros((16, 0), dtype=float)
        return self.chunks.pop(0)


def test_eeg_stream_reads_are_not_delayed_by_dead_slow_or_hanging_dashboards():
    """Gap between consecutive stream reads < 50 ms (poll interval 0) with bad dashboards.

    Before the change every chunk's broadcast waited for the dead socket's
    send timeout (0.3 s here) or the slow socket's 0.6 s send.
    """
    from tests.test_pipeline_runtime_sync import _stream_board_manager

    sample_rate_hz = 125
    signal = np.zeros(sample_rate_hz * 2)
    chunks = [np.tile(chunk, (16, 1)) for chunk in np.split(signal, 25)]
    ref: list = [None]
    board = _TimedChunkBoard(chunks, ref)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    ref[0] = board_manager

    async def exercise():
        healthy = Healthy()
        manager = await _manager_with(
            (Dead(), "ui", None), (Slow(0.6), "ui", None), (AcceptThenHang(), "ui", None),
            (healthy, "ui", None), send_timeout_s=0.3,
        )
        await EEGStreamService(board_manager, manager, poll_interval_s=0.0)._run()
        await asyncio.sleep(0.01)
        await _shutdown(manager)
        return healthy.messages

    received = asyncio.run(exercise())
    gaps = np.diff(board.read_times)
    assert len(board.read_times) >= 20
    assert gaps.max() < PATH_BOUND_S, f"max stream read gap {gaps.max() * 1000:.1f} ms"
    assert received, "the healthy dashboard still gets frames"


@tier1
def test_headset_evidence_rebroadcast_cadence_holds_with_bad_dashboards():
    """A VR receive loop that re-broadcasts each evidence message every 10 ms keeps its cadence.

    This is the shape of eeg/routes_ws.py's telemetry branch (read, then
    ``await ws_mgr.broadcast``); the gap must stay under 10 ms + 50 ms.
    """

    async def exercise():
        manager = await _manager_with(
            (Dead(), "ui", None), (Slow(0.6), "ui", None), (AcceptThenHang(), "ui", None),
            send_timeout_s=1.0,
        )
        stamps = []
        for i in range(20):
            await asyncio.sleep(0.010)  # the next evidence message arrives
            stamps.append(time.monotonic())
            await manager.broadcast(json.dumps({"type": "vr_telemetry", "i": i}))
        await _shutdown(manager)
        return stamps

    gaps = np.diff(asyncio.run(exercise()))
    assert gaps.max() < 0.010 + PATH_BOUND_S, f"max re-broadcast gap {gaps.max() * 1000:.1f} ms"


# --------------------------------------------------------------------------- #
# (2) queue policies
# --------------------------------------------------------------------------- #


@tier1
def test_frames_drop_oldest():
    from eeg.app_runtime.ws_manager import WS_FRAME_QUEUE_MAX

    async def exercise():
        sock = Gated()
        manager = await _manager_with((sock, "ui", None))
        for i in range(100):
            manager.broadcast_nowait(f"f{i}", kind="frame")
            await asyncio.sleep(0)  # the sender takes f0 and parks on the gate
        depth = manager.queue_depth(sock)
        sock.gate.set()
        await manager.drain()
        await _shutdown(manager)
        return depth, sock.messages

    depth, messages = asyncio.run(exercise())
    assert depth == WS_FRAME_QUEUE_MAX
    assert messages == ["f0"] + [f"f{i}" for i in range(100 - WS_FRAME_QUEUE_MAX, 100)]


@tier1
def test_status_messages_coalesce_to_the_latest_and_keep_causal_order():
    async def exercise():
        sock = Gated()
        manager = await _manager_with((sock, "ui", None))
        manager.broadcast_nowait("A", kind="event")
        await asyncio.sleep(0)  # A is in flight
        manager.broadcast_nowait("s1", kind="status", key="protocol_status")
        manager.broadcast_nowait("B", kind="event")
        manager.broadcast_nowait("s2", kind="status", key="protocol_status")
        manager.broadcast_nowait("t1", kind="status", key="vr_telemetry")
        sock.gate.set()
        await manager.drain()
        await _shutdown(manager)
        return sock.messages

    # s1 is replaced by s2, which is sent after B (B happened before s2).
    assert asyncio.run(exercise()) == ["A", "B", "s2", "t1"]


@tier1
def test_an_event_backlog_beyond_its_bound_disconnects_the_client():
    from eeg.app_runtime.ws_manager import WS_EVENT_QUEUE_MAX

    async def exercise():
        sock = Gated()
        manager = await _manager_with((sock, "ui", None))
        for i in range(WS_EVENT_QUEUE_MAX + 2):
            manager.broadcast_nowait(f"e{i}")
            await asyncio.sleep(0)
        for _ in range(3):
            await asyncio.sleep(0)
        registered = sock in manager.clients
        await _shutdown(manager)
        return registered, sock.closed_with

    assert asyncio.run(exercise()) == (False, [1011])


@tier1
def test_a_client_without_send_progress_is_disconnected_after_its_bound():
    """Dashboard bound 0.05 s; checked at 0.25 s (0.2 s margin). VR bound stays 5 s."""

    async def exercise():
        dead, vr = Dead(), Slow(0.08, host="192.168.0.50")
        manager = await _manager_with(
            (dead, "ui", None), (vr, "vr", "run-1"), dashboard_stall_s=0.05, vr_stall_s=5.0,
        )
        await manager.broadcast("x")
        await manager.send_session("run-1", "cmd", role="vr")
        await asyncio.sleep(0.25)
        result = (dead in manager.clients, dead.closed_with, vr in manager.clients, vr.messages)
        await _shutdown(manager)
        return result

    dead_registered, closed, vr_registered, vr_messages = asyncio.run(exercise())
    assert dead_registered is False and closed == [1011]
    # Headset socket: one FIFO, so the earlier broadcast goes first (E3).
    assert vr_registered is True and vr_messages == ["x", "cmd"]


# --------------------------------------------------------------------------- #
# (3)(4) the VR socket
# --------------------------------------------------------------------------- #


def test_a_slow_but_alive_vr_socket_gets_every_command_in_order_and_stays_registered():
    """0.6 s per send, one status broadcast in flight, then commands (eeg F1 shape)."""

    async def exercise():
        vr = Slow(0.6, host="192.168.0.50")
        manager = await _manager_with((vr, "vr", "run-1"))  # default 10 s VR bound
        await manager.broadcast("status")
        await asyncio.sleep(0)
        for i in range(3):
            assert await manager.send_session("run-1", f"cmd-{i}", role="vr") == 1
        assert await manager.drain(timeout_s=3.0)
        result = (vr in manager.clients, vr.messages)
        await _shutdown(manager)
        return result

    assert asyncio.run(exercise()) == (True, ["status", "cmd-0", "cmd-1", "cmd-2"])


@tier1
def test_a_dashboard_stall_never_affects_the_vr_queue():
    async def exercise():
        vr = Healthy("192.168.0.50")
        manager = await _manager_with(
            (Dead(), "ui", None), (AcceptThenHang(), "ui", None), (vr, "vr", "run-1"),
        )
        for i in range(50):
            await manager.broadcast(f"frame-{i}", kind="frame")
            await manager.send_session("run-1", f"cmd-{i}", role="vr")
        started = time.monotonic()
        while manager.queue_depth(vr) and time.monotonic() - started < 0.5:
            await asyncio.sleep(0.001)
        elapsed = time.monotonic() - started
        commands = [m for m in vr.messages if m.startswith("cmd-")]
        await _shutdown(manager)
        return elapsed, commands

    elapsed, commands = asyncio.run(exercise())
    assert commands == [f"cmd-{i}" for i in range(50)]
    assert elapsed < PATH_BOUND_S


@tier1
def test_dashboard_commands_are_never_dropped_or_coalesced_and_go_before_queued_broadcasts():
    """Dashboards keep the command priority lane (the headset uses one FIFO, below)."""

    async def exercise():
        ui = Gated()
        manager = await _manager_with((ui, "ui", "run-1"))
        manager.broadcast_nowait("first-frame", kind="frame")
        await asyncio.sleep(0)  # in flight
        for i in range(40):
            manager.broadcast_nowait(f"f{i}", kind="frame")
            manager.broadcast_nowait("s", kind="status", key="protocol_status")
            manager.send_session_nowait("run-1", f"cmd-{i}", role="ui")
        ui.gate.set()
        await manager.drain()
        await _shutdown(manager)
        return ui.messages

    messages = asyncio.run(exercise())
    assert messages[0] == "first-frame"
    assert messages[1:41] == [f"cmd-{i}" for i in range(40)]


# --------------------------------------------------------------------------- #
# (5) memory bound, (6) shutdown
# --------------------------------------------------------------------------- #


@tier1
def test_a_dead_socket_queue_stays_bounded():
    from eeg.app_runtime.ws_manager import WS_FRAME_QUEUE_MAX

    async def exercise():
        dead = Dead()
        manager = await _manager_with((dead, "ui", None))  # default 10 s bound: still registered
        for i in range(10_000):
            manager.broadcast_nowait(f"f{i}", kind="frame")
            manager.broadcast_nowait(f"s{i}", kind="status", key="protocol_status")
        for i in range(100):
            manager.broadcast_nowait(f"e{i}")
        await asyncio.sleep(0)
        depth = manager.queue_depth(dead)
        await _shutdown(manager)
        return depth

    assert asyncio.run(exercise()) <= WS_FRAME_QUEUE_MAX + 1 + 100


@tier1
def test_remove_and_shutdown_leave_no_task_behind():
    async def exercise():
        a, b, c = Dead(), AcceptThenHang(), Healthy()
        manager = await _manager_with((a, "ui", None), (b, "vr", "r"), (c, "ui", None))
        await manager.broadcast("x")
        await manager.broadcast("y")
        await asyncio.sleep(0)
        await manager.remove(a)
        assert a not in manager.clients
        await manager.shutdown()
        await asyncio.sleep(0)
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return others, manager.clients, manager._channels

    others, clients, channels = asyncio.run(exercise())
    assert others == [] and clients == {} and channels == {}


@tier1
def test_drop_closes_dashboards_only_and_rate_limits_per_host_role_and_kind(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="eeg-vr-emi")

    async def exercise():
        ui, vr = Dead("192.168.0.233"), Dead("192.168.0.233")
        manager = await _manager_with((ui, "ui", None), (vr, "vr", "r"), send_timeout_s=0.03)
        await manager.broadcast("x")
        await asyncio.sleep(0.15)
        await _shutdown(manager)
        return ui.closed_with, vr.closed_with

    # The dashboard is closed so it reconnects; the headset socket is not
    # (eeg-review re-check F1): a replaced page must not carry on the Run.
    assert asyncio.run(exercise()) == ([1011], [])
    drops = [r.getMessage() for r in caplog.records if "dropped websocket" in r.getMessage()]
    assert len(drops) == 2
    assert any("role=ui" in m for m in drops) and any("role=vr" in m for m in drops)


@tier1
def test_broadcast_can_exclude_the_vr_role():
    async def exercise():
        ui, vr = Healthy(), Healthy()
        manager = await _manager_with((ui, "ui", None), (vr, "vr", "r"))
        await manager.broadcast("status", kind="status", key="protocol_status",
                                exclude_roles=("vr",))
        await manager.broadcast("eeg", kind="frame")
        await manager.drain()
        await _shutdown(manager)
        return ui.messages, vr.messages

    assert asyncio.run(exercise()) == (["status", "eeg"], ["eeg"])


@tier1
def test_broadcast_typed_falls_back_to_a_plain_broadcast_on_other_managers():
    from eeg.app_runtime.ws_manager import broadcast_typed

    class Fake:
        def __init__(self):
            self.messages = []

        async def broadcast(self, message):
            self.messages.append(message)

    fake = Fake()
    asyncio.run(broadcast_typed(fake, "m", kind="frame"))
    assert fake.messages == ["m"]


@tier1
def test_a_dropped_vr_socket_is_not_closed_keeps_its_info_until_remove_and_reaches_nothing():
    """eeg-review re-check F1: no reconnect onto a replaced page; the route's
    disconnect cleanup still finds the registration (browser_disconnected)."""

    async def exercise():
        vr = Dead("192.168.0.50")
        manager = await _manager_with((vr, "vr", "run-1"), vr_stall_s=0.03, dashboard_stall_s=5.0)
        assert await manager.send_session("run-1", "cmd-0", role="vr") == 1
        await asyncio.sleep(0.12)
        after_drop = (
            vr in manager.clients,
            (await manager.info(vr)).browser_session_id is None,
            (await manager.info(vr)).role,
            await manager.send_session("run-1", "cmd-1", role="vr"),
            vr.closed_with,
        )
        await manager.remove(vr)
        gone = await manager.info(vr)
        await _shutdown(manager)
        return after_drop, gone

    after_drop, gone = asyncio.run(exercise())
    assert after_drop == (False, True, "vr", 0, [])
    assert gone is None


def _broadcast_calls(module, needle: str):
    """(call node, enclosing If guards) for each broadcast call whose source mentions ``needle``.

    Each guard is ``(test source, branch, negated)``: ``branch`` is "body" or
    "orelse" for where the call sits, ``negated`` whether the test is ``not ...``."""
    import ast
    import inspect

    source = inspect.getsource(module)
    tree = ast.parse(source)
    found = []

    def visit(node, guards):
        if isinstance(node, ast.If):
            negated = isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
            test = ast.get_source_segment(source, node.test) or ""
            for child in node.body:
                visit(child, guards + [(test, "body", negated)])
            for child in node.orelse:
                visit(child, guards + [(test, "orelse", negated)])
            return
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            segment = ast.get_source_segment(source, node) or ""
            if name in {"broadcast", "broadcast_typed", "broadcast_nowait"} and needle in segment:
                found.append((node, guards))
        for child in ast.iter_child_nodes(node):
            visit(child, guards)

    visit(tree, [])
    return found


def _excludes_vr(call) -> bool:
    import ast

    for keyword in call.keywords:
        if keyword.arg == "exclude_roles" and isinstance(keyword.value, (ast.Tuple, ast.List)):
            return any(isinstance(e, ast.Constant) and e.value == "vr" for e in keyword.value.elts)
    return False


@tier1
def test_echoes_of_vr_telemetry_and_protocol_ack_exclude_the_headset():
    """eeg re-check F3 + E6 (AST, S8): route and emulator echoes never go back to a headset."""
    import eeg.app_runtime.protocol_bridge as bridge
    import eeg.routes_ws as routes_ws

    calls = (
        _broadcast_calls(routes_ws, "vr_telemetry")
        + _broadcast_calls(routes_ws, "protocol_ack")
        + _broadcast_calls(bridge, "protocol_ack")
    )
    assert len(calls) == 3  # route telemetry, route protocol_ack, emulator protocol_ack
    assert all(_excludes_vr(call) for call, _ifs in calls)


@tier1
def test_telemetry_of_a_dropped_headset_socket_is_not_rebroadcast():
    """E5: the telemetry echo is guarded by the sender still being registered."""
    import eeg.routes_ws as routes_ws

    calls = _broadcast_calls(routes_ws, "vr_telemetry")
    # R3: in the BODY of an un-negated ``ws_mgr.is_registered(ws)`` test.
    assert calls and all(
        any(test.strip() == "ws_mgr.is_registered(ws)" and branch == "body" and not negated
            for test, branch, negated in guards)
        for _c, guards in calls
    )


# --------------------------------------------------------------------------- #
# Fix round 2 (eeg E1-E6, software S1-S9)
# --------------------------------------------------------------------------- #


@tier1
def test_command_pending_reports_a_backed_up_headset_and_never_awaits():
    """E1: queued count 1, sent [] -> pending; after delivery -> not pending."""
    import inspect

    async def exercise():
        vr = Gated()
        manager = await _manager_with((vr, "vr", "run-1"), (Healthy(), "ui", "run-1"))
        assert not inspect.iscoroutinefunction(manager.command_pending)
        idle = manager.command_pending("run-1", role="vr")
        assert await manager.send_session("run-1", "overlay-hide", role="vr") == 1
        await asyncio.sleep(0)  # mid-send on the gate
        mid_send = manager.command_pending("run-1", role="vr")
        manager.broadcast_nowait("ev")  # an event is not a command
        other_run = manager.command_pending("run-2", role="vr")
        vr.gate.set()
        await manager.drain()
        after = manager.command_pending("run-1", role="vr")
        await _shutdown(manager)
        return idle, mid_send, other_run, after, vr.messages

    assert asyncio.run(exercise()) == (False, True, False, False, ["overlay-hide", "ev"])


@tier1
def test_app_runtime_reports_a_pending_vr_command():
    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime

    async def exercise():
        vr = Gated()
        manager = await _manager_with((vr, "vr", "run-1"))
        runtime = AppProtocolRuntime.__new__(AppProtocolRuntime)
        runtime.ws_manager = manager
        manager.send_session_nowait("run-1", "hide", role="vr")
        pending = runtime.vr_command_pending("run-1")
        vr.gate.set()
        await manager.drain()
        done = runtime.vr_command_pending("run-1")
        await _shutdown(manager)
        return pending, done

    assert asyncio.run(exercise()) == (True, False)


def _stream_with(sockets_roles):
    from tests.test_pipeline_runtime_sync import _stream_board_manager

    sample_rate_hz = 125
    chunks = [np.tile(c, (16, 1)) for c in np.split(np.zeros(sample_rate_hz), 5)]
    ref: list = [None]
    board = _TimedChunkBoard(chunks, ref)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    ref[0] = board_manager

    async def exercise():
        manager = await _manager_with(*sockets_roles)
        await EEGStreamService(board_manager, manager, poll_interval_s=0.0)._run()
        await manager.drain()
        await _shutdown(manager)

    asyncio.run(exercise())


@tier1
def test_eeg_display_frames_are_not_sent_to_the_headset():
    """E2: the headset page never handles eeg_chunk."""
    ui, vr = Healthy(), Healthy("192.168.0.50")
    _stream_with([(ui, "ui", None), (vr, "vr", "run-1")])
    assert ui.messages and vr.messages == []


@tier1
def test_headset_commands_never_overtake_an_earlier_event():
    """E3: one FIFO across commands and events on the headset socket."""

    async def exercise():
        vr = Gated()
        manager = await _manager_with((vr, "vr", "run-1"))
        manager.broadcast_nowait("first")
        await asyncio.sleep(0)  # in flight
        manager.broadcast_nowait("adherence-final(not active)")
        manager.send_session_nowait("run-1", "quest_refresh_request(next)", role="vr")
        manager.broadcast_nowait("later-event")
        vr.gate.set()
        await manager.drain()
        await _shutdown(manager)
        return vr.messages

    assert asyncio.run(exercise()) == [
        "first", "adherence-final(not active)", "quest_refresh_request(next)", "later-event",
    ]


@tier1
def test_a_sender_that_dies_unexpectedly_drops_its_client(caplog):
    """E4: an exception outside the send_text try must not leave a registered, deaf client."""
    import logging

    caplog.set_level(logging.INFO, logger="eeg-vr-emi")

    async def exercise():
        ui = Healthy()
        manager = await _manager_with((ui, "ui", None))
        channel = manager._channels[ui]

        def broken_take(*_a, **_k):
            raise RuntimeError("bug in take")

        channel.take = broken_take
        manager.broadcast_nowait("x")
        for _ in range(5):
            await asyncio.sleep(0)
        registered = ui in manager.clients
        await _shutdown(manager)
        return registered

    assert asyncio.run(exercise()) is False
    assert any("sender" in r.getMessage() and "RuntimeError" in r.getMessage()
               for r in caplog.records)


@tier1
def test_status_is_not_starved_by_frames_deterministic():
    """S1: a client slower than the frame rate still gets the coalesced status.

    One send is released per frame+status pair (the client keeps up with half
    the offered rate); status must take about half of the sends."""

    class Stepped(Healthy):
        def __init__(self):
            super().__init__()
            self.sem = asyncio.Semaphore(0)

        async def send_text(self, m):
            await self.sem.acquire()
            self.messages.append(m)

    async def exercise():
        sock = Stepped()
        manager = await _manager_with((sock, "ui", None))
        for i in range(60):
            manager.broadcast_nowait(f"f{i}", kind="frame")
            manager.broadcast_nowait(f"t{i}", kind="status", key="vr_telemetry")
            sock.sem.release()
            for _ in range(3):
                await asyncio.sleep(0)
        await _shutdown(manager)
        return sock.messages

    messages = asyncio.run(exercise())
    telemetry = [m for m in messages if m.startswith("t")]
    frames = [m for m in messages if m.startswith("f")]
    assert len(messages) >= 55
    assert len(telemetry) >= 0.4 * len(messages), (len(telemetry), len(messages))
    assert len(frames) >= 0.4 * len(messages), (len(frames), len(messages))


def test_status_is_not_starved_by_frames_probe_shape():
    """S1 probe shape (real time, 1.2 s): client 20 msg/s, frames and telemetry at 30 Hz."""

    class Slow20(Healthy):
        async def send_text(self, m):
            await asyncio.sleep(0.05)
            self.messages.append(m)

    async def exercise():
        sock = Slow20()
        manager = await _manager_with((sock, "ui", None))
        for i in range(36):
            manager.broadcast_nowait(f"f{i}", kind="frame")
            manager.broadcast_nowait(f"t{i}", kind="status", key="vr_telemetry")
            await asyncio.sleep(1 / 30)
        await _shutdown(manager)
        return sock.messages

    messages = asyncio.run(exercise())
    telemetry = [m for m in messages if m.startswith("t")]
    # ~24 sends in 1.2 s; about half should be telemetry.
    assert len(telemetry) >= 0.3 * len(messages) > 0, (len(telemetry), len(messages))


@tier1
def test_send_text_raising_drops_the_client():
    class Raising(Healthy):
        async def send_text(self, _m):
            raise ConnectionResetError("reset")

    async def exercise():
        bad, good = Raising(), Healthy()
        manager = await _manager_with((bad, "ui", None), (good, "ui", None))
        await manager.broadcast("x")
        await manager.drain()
        result = (bad in manager.clients, good.messages, bad.closed_with)
        await _shutdown(manager)
        return result

    assert asyncio.run(exercise()) == (False, ["x"], [1011])


@tier1
def test_command_lane_overflow_drops_the_client():
    from eeg.app_runtime.ws_manager import WS_COMMAND_QUEUE_MAX

    async def exercise():
        ui = Gated()
        manager = await _manager_with((ui, "ui", "r"))
        counts = [manager.send_session_nowait("r", f"c{i}", role="ui")
                  for i in range(WS_COMMAND_QUEUE_MAX + 2)]
        registered = ui in manager.clients
        await _shutdown(manager)
        return counts[-1], registered

    assert asyncio.run(exercise()) == (0, False)


@tier1
def test_status_key_overflow_drops_the_client():
    from eeg.app_runtime.ws_manager import WS_STATUS_KEYS_MAX

    async def exercise():
        ui = Gated()
        manager = await _manager_with((ui, "ui", None))
        manager.broadcast_nowait("in-flight")
        await asyncio.sleep(0)
        for i in range(WS_STATUS_KEYS_MAX + 1):
            manager.broadcast_nowait("s", kind="status", key=f"k{i}")
        registered = ui in manager.clients
        await _shutdown(manager)
        return registered

    assert asyncio.run(exercise()) is False


@tier1
def test_unknown_broadcast_kind_raises():
    async def exercise():
        manager = await _manager_with((Healthy(), "ui", None))
        try:
            with pytest.raises(ValueError):
                manager.broadcast_nowait("x", kind="telemetry")
        finally:
            await _shutdown(manager)

    asyncio.run(exercise())


@tier1
def test_a_drop_racing_a_mid_send_sender_is_idempotent():
    async def exercise():
        ui = Gated()
        manager = await _manager_with((ui, "ui", None))
        manager.broadcast_nowait("x")
        await asyncio.sleep(0)  # mid-send
        manager._drop(ui, "test drop")
        manager._drop(ui, "test drop again")
        ui.gate.set()
        for _ in range(5):
            await asyncio.sleep(0)
        result = (ui in manager.clients, ui.closed_with)
        await _shutdown(manager)
        return result

    assert asyncio.run(exercise()) == (False, [1011])


@tier1
def test_add_is_refused_after_shutdown():
    async def exercise():
        manager = await _manager_with()
        await manager.shutdown()
        return await manager.add(Healthy())

    assert asyncio.run(exercise()) is False


@tier1
def test_shutdown_closes_the_manager_only_for_the_loop_it_ran_on():
    """Release gate 2026-11-09 (Tier 1, gate5 F5 closed 1013): one AppState and one
    manager serve every app lifespan in a process. shutdown() refuses later adds on
    the loop that is shutting down; a later serving loop gets a working manager."""
    manager = WSClientManager()

    async def close_it():
        await manager.shutdown()
        return await manager.add(Healthy())

    async def serve_again():
        sock = Healthy()
        accepted = await manager.add(sock)
        await manager.broadcast("x")
        drained = await manager.drain()
        await manager.shutdown()
        return accepted, drained, sock.messages

    assert asyncio.run(close_it()) is False
    assert asyncio.run(serve_again()) == (True, True, ["x"])


@tier1
def test_ws_route_accepts_a_client_after_an_earlier_app_lifespan():
    """The Tier 1 order that failed: an earlier test ran the app lifespan (its
    shutdown shut the shared manager), then a test without a lifespan connects."""
    import main
    from fastapi.testclient import TestClient

    with TestClient(main.app):
        pass
    with TestClient(main.app).websocket_connect("/ws/eeg") as ws:
        ws.send_json({"type": "phase_diagnostic_latest_request.v1", "request_id": "after-lifespan"})
        reply = ws.receive_json()
    assert reply["type"] == "phase_diagnostic_latest_response.v1"
    assert reply["request_id"] == "after-lifespan"


# --------------------------------------------------------------------------- #
# Fix round 3: a headset drop must not make an unsent command look delivered
# --------------------------------------------------------------------------- #


class Hung(Healthy):
    async def send_text(self, _m):
        await asyncio.sleep(3600)


@tier1
def test_a_command_discarded_by_a_stall_drop_stays_pending_even_after_remove():
    """R1 / R2-1 (probe dropped_pending.py): queued, then the headset is dropped."""

    async def exercise():
        vr = Hung("192.168.0.50")
        manager = await _manager_with((vr, "vr", "RUN1"), vr_stall_s=0.05)
        manager.send_session_nowait("RUN1", "overlay_show", role="vr")
        manager.send_session_nowait("RUN1", "overlay_hide", role="vr")
        await asyncio.sleep(0)
        before = manager.command_pending("RUN1")
        await asyncio.sleep(0.2)
        after_drop = (manager.command_pending("RUN1"), manager.is_registered(vr))
        delivery = manager.command_delivery("RUN1", role="vr")
        await manager.remove(vr)  # the route's disconnect cleanup
        after_remove = manager.command_pending("RUN1")
        other = manager.command_pending("RUN2")
        await _shutdown(manager)
        return before, after_drop, delivery, after_remove, other

    before, after_drop, delivery, after_remove, other = asyncio.run(exercise())
    assert before is True
    assert after_drop == (True, False)
    assert delivery == {"outstanding": 2, "discarded_at_drop": 2}
    assert after_remove is True and other is False


@tier1
def test_a_drop_inside_the_settling_window_keeps_the_hide_pending():
    """probe_e1.py drop_during_settle_case, scaled: the show stalls, the hide is queued,
    and the stall bound expires inside the settling window."""

    async def exercise():
        vr = Hung("192.168.0.50")
        manager = await _manager_with((vr, "vr", "RUN"), vr_stall_s=0.10)
        await manager.send_session("RUN", "overlay-show", role="vr")  # starts, never finishes
        await asyncio.sleep(0.085)
        await manager.send_session("RUN", "overlay-hide", role="vr")
        at_queue = manager.command_pending("RUN", role="vr")
        await asyncio.sleep(0.05)  # the drop fires at 0.10 s, inside this window
        at_check = manager.command_pending("RUN", role="vr")
        registered = manager.is_registered(vr)
        await _shutdown(manager)
        return at_queue, at_check, registered

    assert asyncio.run(exercise()) == (True, True, False)


@tier1
def test_written_commands_are_no_longer_pending_and_a_healthy_headset_clears():
    async def exercise():
        vr = Healthy("192.168.0.50")
        manager = await _manager_with((vr, "vr", "RUN"))
        await manager.send_session("RUN", "overlay-show", role="vr")
        await manager.send_session("RUN", "overlay-hide", role="vr")
        await manager.drain()
        result = (manager.command_pending("RUN", role="vr"),
                  manager.command_delivery("RUN", role="vr"), vr.messages)
        await _shutdown(manager)
        return result

    assert asyncio.run(exercise()) == (
        False, {"outstanding": 0, "discarded_at_drop": 0}, ["overlay-show", "overlay-hide"],
    )


# --------------------------------------------------------------------------- #
# Fix round 4: bookkeeping is scoped to the executing attempt, not the slot
# --------------------------------------------------------------------------- #


@tier1
def test_a_new_command_scope_clears_a_previous_attempts_drop_on_the_same_run_id():
    """R3-1 (probe_r3.py): retry of the same run_id after a headset drop."""

    async def exercise():
        hung = Hung("192.168.0.50")
        manager = await _manager_with((hung, "vr", "run_003"), vr_stall_s=0.05)
        manager.begin_command_scope("run_003", role="vr")
        manager.send_session_nowait("run_003", "overlay_hide", role="vr")
        await asyncio.sleep(0.15)  # stall drop
        attempt1 = manager.command_delivery("run_003", role="vr")
        await manager.remove(hung)
        manager.begin_command_scope("run_003", role="vr")  # attempt 2 starts
        fresh = manager.command_delivery("run_003", role="vr")
        page = Healthy("192.168.0.50")
        assert await manager.add(page)
        await manager.register(page, role="vr", session_id="run_003")
        await manager.send_session("run_003", "overlay_hide", role="vr")
        await manager.drain()
        attempt2 = manager.command_delivery("run_003", role="vr")
        await _shutdown(manager)
        return attempt1, fresh, attempt2

    attempt1, fresh, attempt2 = asyncio.run(exercise())
    assert attempt1 == {"outstanding": 1, "discarded_at_drop": 1}
    assert fresh == {"outstanding": 0, "discarded_at_drop": 0}
    assert attempt2 == {"outstanding": 0, "discarded_at_drop": 0}


@tier1
def test_a_stale_late_write_from_the_previous_attempt_does_not_clear_the_new_attempt():
    """A command written after the scope reset is booked to ITS attempt, never the new one."""

    class Stepped(Healthy):
        def __init__(self):
            super().__init__()
            self.sem = asyncio.Semaphore(0)

        async def send_text(self, m):
            await self.sem.acquire()
            self.messages.append(m)

    async def settle():
        for _ in range(5):
            await asyncio.sleep(0)

    async def exercise():
        page = Stepped()
        manager = await _manager_with((page, "vr", "run_003"))
        manager.begin_command_scope("run_003", role="vr")
        manager.send_session_nowait("run_003", "old-hide", role="vr")
        await settle()  # mid-send, blocked
        manager.begin_command_scope("run_003", role="vr")  # attempt 2 starts
        manager.send_session_nowait("run_003", "new-hide", role="vr")
        page.sem.release()  # ONLY the stale write completes
        await settle()
        after_stale = (list(page.messages), manager.command_delivery("run_003", role="vr"))
        page.sem.release()
        await manager.drain()
        done = manager.command_delivery("run_003", role="vr")
        await _shutdown(manager)
        return after_stale, done

    (messages, after_stale), done = asyncio.run(exercise())
    assert messages == ["old-hide"]
    assert after_stale == {"outstanding": 1, "discarded_at_drop": 0}  # new-hide still unwritten
    assert done == {"outstanding": 0, "discarded_at_drop": 0}


@tier1
def test_an_overflowing_command_counts_as_discarded_and_unwritten():
    """software F3: the command that did not fit is not silently forgotten."""
    from eeg.app_runtime.ws_manager import WS_COMMAND_QUEUE_MAX

    async def exercise():
        vr = Gated()
        manager = await _manager_with((vr, "vr", "r"))
        manager.begin_command_scope("r", role="vr")
        for i in range(WS_COMMAND_QUEUE_MAX + 2):
            manager.send_session_nowait("r", f"c{i}", role="vr")
        result = manager.command_delivery("r", role="vr")
        await _shutdown(manager)
        return result

    result = asyncio.run(exercise())
    # 512 queued (incl. one mid-send) discarded at the drop, plus the one that overflowed.
    assert result["discarded_at_drop"] == WS_COMMAND_QUEUE_MAX + 1
    assert result["outstanding"] == WS_COMMAND_QUEUE_MAX + 1
