"""WebSocket client registry for the app_runtime package.

Originally part of the move-only split of the former single-file
``eeg/app_runtime.py``. Since a later design change the outbound path is
non-blocking by design: **no acquisition, timing or protocol step ever awaits a
UI send.**

Design
------
* Every connected socket has its own ``_ClientChannel``: its own bounded
  outbound queues, drained by its own sender task. No queue, lock or task is
  shared between sockets, so a dead or slow socket affects only itself.
* ``broadcast`` and ``send_session`` only enqueue (no socket I/O, no await
  on any socket); they stay ``async`` so existing ``await`` call sites keep
  working, and ``broadcast_nowait`` / ``send_session_nowait`` are the
  synchronous forms (event-loop thread only; from a worker thread use
  ``asyncio.run_coroutine_threadsafe(manager.broadcast(...), loop)`` or
  ``loop.call_soon_threadsafe``).
* Two lanes per channel:
  - **command lane** (``send_session``; VR commands such as conditions,
    BLACK, evidence overlays, immersive exit) strict FIFO, never dropped or
    coalesced. Bound ``WS_COMMAND_QUEUE_MAX``; overflowing it disconnects the
    client. On a dashboard commands go before anything in the broadcast lane;
    on the headset socket commands, events and status form ONE FIFO, so a
    command never overtakes an earlier event. ``command_pending`` /
    ``command_delivery`` tell a caller, without awaiting, whether every
    command for a session has been WRITTEN TO THE TRANSPORT (not shown on the
    page: the overlay hide has no applied-acknowledgement); a command its
    socket was dropped or removed before writing counts as unwritten for good.
  - **broadcast lane**, by ``kind``:
    ``"frame"`` (EEG stream chunks) drop-OLDEST, at most ``WS_FRAME_QUEUE_MAX``
    ``"status"`` (protocol status, headset telemetry) COALESCED to the latest
    per ``key`` (the newer message takes the later slot, so it is never sent
    ahead of an event that happened before it), at most ``WS_STATUS_KEYS_MAX``
    keys; ``"event"`` (everything else) FIFO, at most ``WS_EVENT_QUEUE_MAX``
    overflowing it disconnects the client (a page that far behind must
    reconnect, not show a silently gapped history).
  Events and status leave in the order they were enqueued; frames are an
  independent stream and take turns with them, so neither starves the other.
* A client whose current send makes no progress for its role's stall bound
  (``WS_DASHBOARD_STALL_S`` / ``WS_VR_STALL_S``), or whose non-droppable lane
  overflows, is dropped: no further message is queued for it.
  - A dashboard is also closed with code 1011 (best effort, never awaited by a
    caller) so the page reconnects its socket (``static/eeg_stream.js``).
  - A headset ("vr") socket is NOT closed (re-check)
    a reconnecting page would be a replaced, non-authoritative browser the
    refresh coordinator never saw disconnect. It stays connected but receives
    nothing, so the next command reaches 0 clients and the conductor fails
    closed; its registration stays readable via ``info`` until ``remove``
    so the route's disconnect cleanup still calls
    ``refresh_coordinator.browser_disconnected``.
* ``remove`` (disconnect) and ``shutdown`` (app exit) cancel and await the
  sender tasks, so no task is left pending; ``add`` is refused after
  ``shutdown`` on the event loop it ran on (a later serving loop, i.e. a new
  app lifespan in the same process, is served). A sender that ends on an
  unexpected error drops its client.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

from fastapi import WebSocket

from eeg.app_runtime.shared import DEFAULT_MAX_WS_CLIENTS, logger

#: A dashboard (any non-"vr" role) whose current send has made no progress for
#: this long is dropped and closed. 10 s rides out a Wi-Fi hiccup or a briefly
#: throttled background tab (a few seconds) without keeping a frozen tab around;
#: memory is not the constraint (every queue is bounded below), and nothing on
#: the acquisition/timing path ever waits for it.
WS_DASHBOARD_STALL_S = 10.0
#: Same bound for the headset page ("vr" role). Its commands stay queued in
#: order through a stall shorter than this and are delivered when the link
#: recovers; the conductor's own ACK timeout decides whether the Run can go on.
WS_VR_STALL_S = 10.0
#: Broadcast lane: newest EEG frames kept per client (~1 s at the 30 Hz poll).
WS_FRAME_QUEUE_MAX = 32
#: Broadcast lane: distinct coalesced status keys per client.
WS_STATUS_KEYS_MAX = 64
#: Broadcast lane: queued one-off events per client before it is disconnected.
WS_EVENT_QUEUE_MAX = 256
#: Command lane (send_session): queued commands per client before it is disconnected.
WS_COMMAND_QUEUE_MAX = 512
#: A single send slower than this is logged (WARNING, rate-limited).
WS_SLOW_SEND_WARN_S = 0.25
#: At most one WARNING per (host, role, kind) in this interval; the rest are counted.
WS_WARNING_INTERVAL_S = 5.0
#: How long remove/shutdown wait for a cancelled sender or close to finish.
WS_TASK_CANCEL_WAIT_S = 1.0

BROADCAST_KINDS = ("frame", "status", "event")


@dataclass
class WSClientInfo:
    """
    Metadata associated with a connected WebSocket client.
    """
    role: str = "unknown"
    session_id: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    browser_session_id: Optional[str] = None
    connection_generation: Optional[int] = None


class _QueueOverflow(Exception):
    """A non-droppable lane is full: the client is too far behind."""


class _ClientChannel:
    """One socket's outbound queues (see the module docstring)."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        # (seq, message, (session_id, role)) -- the key ties it to the
        # manager's per-session written/discarded bookkeeping.
        self.commands: collections.deque[tuple[int, str, tuple]] = collections.deque()
        self.frames: collections.deque[tuple[int, str]] = collections.deque(
            maxlen=WS_FRAME_QUEUE_MAX
        )
        self.events: collections.deque[tuple[int, str]] = collections.deque()
        self.status: collections.OrderedDict[str, tuple[int, str]] = collections.OrderedDict()
        self.wakeup = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self.in_flight = False
        self.in_flight_ref: Optional[tuple] = None  # ((session, role), seq) of a command
        self.frame_turn = False
        self.frames_dropped = 0
        self.statuses_coalesced = 0

    def pending(self) -> int:
        return len(self.commands) + len(self.frames) + len(self.events) + len(self.status)

    def unwritten_command_refs(self) -> list[tuple]:
        """``((session, role), seq)`` of every command queued or mid-send here."""
        refs = [(key, seq) for seq, _message, key in self.commands]
        if self.in_flight and self.in_flight_ref is not None:
            refs.append(self.in_flight_ref)
        return refs

    def put_command(self, seq: int, message: str, key: tuple) -> None:
        if len(self.commands) >= WS_COMMAND_QUEUE_MAX:
            raise _QueueOverflow(f"command queue full ({WS_COMMAND_QUEUE_MAX})")
        self.commands.append((seq, message, key))
        self.wakeup.set()

    def put_broadcast(self, seq: int, message: str, kind: str, key: Optional[str]) -> None:
        if kind == "frame":
            if len(self.frames) == self.frames.maxlen:
                self.frames_dropped += 1  # deque(maxlen) drops the oldest
            self.frames.append((seq, message))
        elif kind == "status":
            status_key = key or "status"
            if status_key in self.status:
                self.statuses_coalesced += 1
                del self.status[status_key]  # the newer one takes the later slot
            elif len(self.status) >= WS_STATUS_KEYS_MAX:
                raise _QueueOverflow(f"status keys full ({WS_STATUS_KEYS_MAX})")
            self.status[status_key] = (seq, message)
        else:
            if len(self.events) >= WS_EVENT_QUEUE_MAX:
                raise _QueueOverflow(f"event queue full ({WS_EVENT_QUEUE_MAX})")
            self.events.append((seq, message))
        self.wakeup.set()

    def take(self, *, headset: bool) -> Optional[tuple[str, Optional[tuple]]]:
        """Next ``(message, command_ref)`` or None (``command_ref`` is None for broadcasts).

        - Dashboards: any queued command first.
        - Ordered stream: events and coalesced status by sequence number; on
          the headset socket commands join it (one FIFO, so a command never
          overtakes an earlier event).
        - Frames are an independent stream with no causal link to the ordered
          one: when both have something waiting they take turns, so neither a
          fast status key nor the frame rate can starve the other.
        """
        if self.commands and not headset:
            seq, message, key = self.commands.popleft()
            return message, (key, seq)
        heads = []
        if self.events:
            heads.append((self.events[0][0], "event"))
        if self.status:
            heads.append((next(iter(self.status.values()))[0], "status"))
        if headset and self.commands:
            heads.append((self.commands[0][0], "command"))
        if heads and self.frames:
            use_frame = self.frame_turn
            self.frame_turn = not self.frame_turn
        else:
            use_frame = bool(self.frames)
        if use_frame:
            return self.frames.popleft()[1], None
        if not heads:
            return None
        _seq, lane = min(heads)
        if lane == "event":
            return self.events.popleft()[1], None
        if lane == "command":
            seq, message, key = self.commands.popleft()
            return message, (key, seq)
        return self.status.popitem(last=False)[1][1], None


class WSClientManager:
    """
    Registry of connected WebSocket clients with per-client, non-blocking outbound queues.

    Manages connections, roles, and broadcasts to attached front-end clients.
    """

    def __init__(
        self,
        max_clients: int = DEFAULT_MAX_WS_CLIENTS,
        *,
        send_timeout_s: Optional[float] = None,
        dashboard_stall_s: float = WS_DASHBOARD_STALL_S,
        vr_stall_s: float = WS_VR_STALL_S,
    ) -> None:
        """
        Initialize the WebSocket manager.

        Parameters
        ----------
        max_clients : int, optional
            The maximum number of simultaneous connections allowed. Defaults to 10.
        send_timeout_s : float, optional
            Legacy name: when given, the no-progress bound for every role.
        dashboard_stall_s, vr_stall_s : float, optional
            No-progress bound per role (named constants by default).
        """
        self.max_clients = int(max_clients)
        if send_timeout_s is not None:
            dashboard_stall_s = vr_stall_s = float(send_timeout_s)
        self.dashboard_stall_s = max(0.01, float(dashboard_stall_s))
        self.vr_stall_s = max(0.01, float(vr_stall_s))
        self.clients: dict[WebSocket, WSClientInfo] = {}
        self._channels: dict[WebSocket, _ClientChannel] = {}
        self._seq = itertools.count()
        # The event loop shutdown ran on: add is refused on that loop only.
        # One AppState (and so one manager) serves every app lifespan of the
        # process; a later serving loop (tests reuse main.app) is a fresh
        # serving period, not a closed manager (release gate).
        self._closed_loop: Optional[asyncio.AbstractEventLoop] = None
        # Per (session_id, role, scope) sequence numbers of commands queued
        # but not yet written to the transport (count per seq: one per target
        # client), and how many were discarded when their socket was dropped,
        # removed or overflowed. A discarded command stays unwritten, so
        # command_pending stays True for that scope: a headset dropped
        # a live attempt is itself "unreached".
        # ``scope`` is the attempt generation of the (session_id, role) a Run
        # slot's run_id is reused by every attempt of the slot, so the conductor
        # begins a new scope at the start of each attempt (begin_command_scope)
        # and only the current scope is reported. A command
        # carries the scope it was queued in, so a stale late write from an
        # earlier attempt can only settle its own (old) scope.
        self._unwritten: dict[tuple, collections.Counter] = {}
        self._discarded: collections.Counter = collections.Counter()
        self._scope: dict[tuple, int] = {}
        # (host, role, kind) -> (last WARNING monotonic time, suppressed count)
        self._warned: dict[tuple[str, str, str], tuple[float, int]] = {}
        # Strong references to background tasks: closes of dropped sockets and
        # cancelled senders still unwinding.
        self._bg_tasks: set[asyncio.Task] = set()
        # Dropped (not closed) headset sockets: registration kept for the
        # route's disconnect cleanup until remove.
        self._dropped_info: dict[WebSocket, WSClientInfo] = {}

    # ------------------------------------------------------------------ #
    # diagnostics
    # ------------------------------------------------------------------ #

    def _peer(self, ws: WebSocket) -> tuple[str, str]:
        client = getattr(ws, "client", None)
        host = getattr(client, "host", None) or "unknown"
        info = self.clients.get(ws)
        return str(host), (info.role if info is not None else "unregistered")

    def _warn(self, kind: str, ws: WebSocket, text: str, *args) -> None:
        """One WARNING per (host, role, kind) per WS_WARNING_INTERVAL_S; the rest counted.

        Keyed on the role too, so a dying dashboard tab on the headset's host
        cannot hide the VR socket's own warning."""
        host, role = self._peer(ws)
        key = (host, role, kind)
        now = time.monotonic()
        last, suppressed = self._warned.get(key, (None, 0))
        if last is not None and now - last < WS_WARNING_INTERVAL_S:
            self._warned[key] = (last, suppressed + 1)
            return
        self._warned[key] = (now, 0)
        logger.warning(
            "WebSocket " + text + " (peer=%s role=%s%s)",
            *args, host, role,
            f", {suppressed} similar suppressed" if suppressed else "",
        )

    def _stall_bound(self, ws: WebSocket) -> float:
        info = self.clients.get(ws)
        return self.vr_stall_s if info is not None and info.role == "vr" else self.dashboard_stall_s

    def queue_depth(self, ws: WebSocket) -> int:
        """Messages waiting for ``ws`` (0 when it is not registered)."""
        channel = self._channels.get(ws)
        return channel.pending() if channel is not None else 0

    # ------------------------------------------------------------------ #
    # sender
    # ------------------------------------------------------------------ #

    async def _sender(self, channel: _ClientChannel) -> None:
        ws = channel.ws
        loop = asyncio.get_running_loop()
        while True:
            info = self.clients.get(ws)
            taken = channel.take(headset=info is not None and info.role == "vr")
            if taken is None:
                channel.wakeup.clear()
                await channel.wakeup.wait()
                continue
            message, ref = taken
            started = loop.time()
            bound = self._stall_bound(ws)
            channel.in_flight = True
            channel.in_flight_ref = ref
            try:
                await asyncio.wait_for(ws.send_text(message), timeout=bound)
            except TimeoutError:
                self._warn("stall", ws, "no send progress for %.1f s", bound)
                self._drop(ws, f"no send progress for {bound:.1f} s", from_sender=True)
                return
            except Exception as exc:
                self._drop(ws, f"send failed: {type(exc).__name__}", from_sender=True)
                return
            finally:
                channel.in_flight = False
            if ref is not None:
                self._command_written(ref)
            channel.in_flight_ref = None
            elapsed = loop.time() - started
            if elapsed > WS_SLOW_SEND_WARN_S:
                self._warn("slow", ws, "slow send %.0f ms (%d queued)", elapsed * 1000.0,
                           channel.pending())

    def _attach(self, ws: WebSocket, info: Optional[WSClientInfo] = None) -> None:
        """Register ``ws`` and start its sender (synchronous; event loop only)."""
        self.clients[ws] = info or WSClientInfo()
        channel = _ClientChannel(ws)
        self._channels[ws] = channel
        channel.task = asyncio.get_running_loop().create_task(self._sender(channel))
        channel.task.add_done_callback(lambda task, ws=ws: self._sender_ended(ws, task))

    def _sender_ended(self, ws: WebSocket, task: asyncio.Task) -> None:
        """A sender that died on an unexpected error must not leave a deaf client."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return  # it ended through _drop already
        self._warn("sender_died", ws, "sender ended unexpectedly: %s: %s",
                   type(exc).__name__, exc)
        self._drop(ws, f"sender failed: {type(exc).__name__}")

    def _command_written(self, ref: tuple) -> None:
        key, seq = ref
        counter = self._unwritten.get(key)
        if counter is None:
            return
        counter[seq] -= 1
        if counter[seq] <= 0:
            del counter[seq]

    def _detach(self, ws: WebSocket) -> Optional[asyncio.Task]:
        self.clients.pop(ws, None)
        channel = self._channels.pop(ws, None)
        if channel is None:
            return None
        # Commands this socket never wrote stay unwritten; count them as discarded.
        for key, _seq in channel.unwritten_command_refs():
            self._discarded[key] += 1
        channel.commands.clear()
        channel.in_flight_ref = None
        return channel.task

    def _drop(self, ws: WebSocket, reason: str, *, from_sender: bool = False) -> None:
        """Remove a dead, stalled or overflowing socket and close it (best effort)."""
        if ws not in self.clients and ws not in self._channels:
            return
        self._warn("drop", ws, "dropped websocket: %s", reason)
        info = self.clients.get(ws)
        task = self._detach(ws)
        if task is not None and not from_sender:
            task.cancel()
            self._keep(task)
        if info is not None and info.role == "vr":
            self._dropped_info[ws] = info  # not closed: see the module docstring
            return
        close = getattr(ws, "close", None)
        if callable(close):
            self._keep(asyncio.get_running_loop().create_task(self._close_quietly(close)))

    def _keep(self, task: asyncio.Task) -> None:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    async def _close_quietly(close) -> None:
        try:
            await asyncio.wait_for(close(code=1011), timeout=WS_TASK_CANCEL_WAIT_S)
        except Exception:  # best effort; a close failure is not news
            pass

    # ------------------------------------------------------------------ #
    # registry
    # ------------------------------------------------------------------ #

    async def add(self, ws: WebSocket) -> bool:
        """
        Add a newly connected WebSocket to the registry and start its sender.

        Returns
        -------
        bool
            True if the client was added, False if the max client limit was reached.
        """
        if self._closed_loop is asyncio.get_running_loop():
            return False
        if len(self.clients) >= self.max_clients:
            return False
        self._attach(ws)
        return True

    async def remove(self, ws: WebSocket) -> None:
        """
        Remove a disconnected WebSocket and cancel its sender (bounded wait).
        """
        self._dropped_info.pop(ws, None)
        task = self._detach(ws)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=WS_TASK_CANCEL_WAIT_S)

    async def shutdown(self) -> None:
        """Cancel every sender and pending close at app shutdown (bounded wait).

        Later adds on this event loop are refused; a later serving loop (a new
        app lifespan in the same process) gets a working manager."""
        self._closed_loop = asyncio.get_running_loop()
        self._dropped_info.clear()
        tasks = [task for ws in list(self._channels) if (task := self._detach(ws)) is not None]
        tasks.extend(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=WS_TASK_CANCEL_WAIT_S)

    async def drain(self, timeout_s: float = 1.0) -> bool:
        """Wait until every queue is empty and no send is in flight (tests, diagnostics).

        Never used on a timing path."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while any(
            channel.pending() or channel.in_flight for channel in self._channels.values()
        ):
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.005)
        return True

    async def register(
        self,
        ws: WebSocket,
        *,
        role: str,
        session_id: Optional[str] = None,
        metadata: Optional[dict] = None,
        browser_session_id: Optional[str] = None,
        connection_generation: Optional[int] = None,
    ) -> None:
        """
        Register a client's role and session ID after they connect.
        """
        if ws in self.clients:
            self.clients[ws] = WSClientInfo(
                role=role,
                session_id=session_id,
                metadata=metadata or {},
                browser_session_id=browser_session_id,
                connection_generation=connection_generation,
            )

    def is_registered(self, ws: WebSocket) -> bool:
        """True while ``ws`` is registered (False once it was dropped or removed)."""
        return ws in self.clients

    def _matching_keys(self, session_id: str, role: Optional[str]) -> list[tuple]:
        return [
            key for key in set(self._unwritten) | set(self._discarded)
            if key[0] == session_id and (role is None or key[1] == role)
            and key[2] == self._scope.get((key[0], key[1]), 0)
        ]

    def begin_command_scope(self, session_id: str, role: str = "vr") -> int:
        """Start a new command-bookkeeping scope for ``(session_id, role)``; returns it.

        Called by the Run's owner (the conductor) at the start of each
        attempt, before its first headset command; the conductor runs one
        attempt at a time, so no attempt is active for the session when it is
        called. Earlier scopes' bookkeeping is forgotten (bounded memory); a
        late write of an earlier scope's command settles nothing in the new
        scope. Event-loop thread only; never awaits."""
        scope_key = (session_id, role)
        scope = self._scope.get(scope_key, 0) + 1
        self._scope[scope_key] = scope
        for key in [k for k in set(self._unwritten) | set(self._discarded)
                    if k[0] == session_id and k[1] == role and k[2] < scope]:
            self._unwritten.pop(key, None)
            self._discarded.pop(key, None)
        return scope

    def command_pending(self, session_id: str, role: Optional[str] = "vr") -> bool:
        """Has any command queued for ``session_id`` not been written to the transport?

        Only the current attempt scope counts (``begin_command_scope``). True
        while a command is queued or mid-send, and also -- until the next scope
        -- when its socket was dropped, removed or overflowed before writing it
        (a headset dropped under a live attempt is itself unreached). "Written"
        means handed to the ASGI transport, NOT shown on the headset: the
        overlay hide has no applied-acknowledgement. Reads bookkeeping only;
        never awaits. Event-loop thread only.

        This deliberately diverges from the refresh coordinator's rule: the
        coordinator keeps the Run after a page reload and only invalidates an
        active epoch; this guard reports unreached when ANY headset page of the
        session -- including a stale, non-authoritative tab -- was dropped with
        a command unwritten. Fail-closed is the intended direction."""
        return self.command_delivery(session_id, role)["outstanding"] > 0

    def command_delivery(self, session_id: str, role: Optional[str] = "vr") -> dict:
        """``{"outstanding": n, "discarded_at_drop": m}`` for ``session_id`` (see command_pending).

        ``outstanding`` counts commands not yet written to the transport;
        ``discarded_at_drop`` how many of all commands were dropped with their
        socket. Event-loop thread only; never awaits."""
        outstanding = discarded = 0
        for key in self._matching_keys(session_id, role):
            outstanding += sum((self._unwritten.get(key) or {}).values())
            discarded += self._discarded.get(key, 0)
        return {"outstanding": outstanding, "discarded_at_drop": discarded}

    async def info(self, ws: WebSocket) -> Optional[WSClientInfo]:
        """Registration metadata for a socket (also for a dropped, unclosed headset socket)."""
        return self.clients.get(ws) or self._dropped_info.get(ws)

    # ------------------------------------------------------------------ #
    # sending: enqueue only, never awaits a socket
    # ------------------------------------------------------------------ #

    def broadcast_nowait(
        self,
        message: str,
        *,
        kind: str = "event",
        key: Optional[str] = None,
        exclude_roles: Iterable[str] = (),
    ) -> int:
        """Queue ``message`` for every client (except ``exclude_roles``); returns clients queued.

        ``kind`` is ``"frame"`` (drop-oldest), ``"status"`` (coalesced per
        ``key``) or ``"event"`` (FIFO); see the module docstring. Event-loop
        thread only."""
        if kind not in BROADCAST_KINDS:
            raise ValueError(f"unknown broadcast kind {kind!r}")
        excluded = frozenset(exclude_roles)
        seq = next(self._seq)
        queued = 0
        for ws, info in list(self.clients.items()):
            if info.role in excluded:
                continue
            channel = self._channels.get(ws)
            if channel is None:
                continue
            try:
                channel.put_broadcast(seq, message, kind, key)
            except _QueueOverflow as exc:
                self._drop(ws, str(exc))
                continue
            queued += 1
        return queued

    async def broadcast(
        self,
        message: str,
        *,
        kind: str = "event",
        key: Optional[str] = None,
        exclude_roles: Iterable[str] = (),
    ) -> None:
        """
        Queue a message for all connected clients. Never waits for any socket.

        Parameters
        ----------
        message : str
            The message payload (usually JSON).
        kind, key : str, optional
            Queue policy (see ``broadcast_nowait``).
        exclude_roles : iterable of str, optional
            Registered roles that do not receive this message (for example
            ``("vr",)`` for operator-only status traffic).
        """
        self.broadcast_nowait(message, kind=kind, key=key, exclude_roles=exclude_roles)

    def send_session_nowait(self, session_id: str, message: str, role: Optional[str] = None) -> int:
        """Queue a command (FIFO, never dropped) for the session's clients; returns clients queued.

        Event-loop thread only (see the module docstring)."""
        seq = next(self._seq)
        queued = 0
        for ws, info in list(self.clients.items()):
            if info.session_id != session_id or (role is not None and info.role != role):
                continue
            channel = self._channels.get(ws)
            if channel is None:
                continue
            key = (session_id, info.role, self._scope.get((session_id, info.role), 0))
            try:
                channel.put_command(seq, message, key)
            except _QueueOverflow as exc:
                # The command that did not fit is unwritten and discarded too.
                self._unwritten.setdefault(key, collections.Counter())[seq] += 1
                self._discarded[key] += 1
                self._drop(ws, str(exc))
                continue
            self._unwritten.setdefault(key, collections.Counter())[seq] += 1
            queued += 1
        return queued

    async def session_client_count(self, session_id: str, role: Optional[str] = None) -> int:
        """Number of connected clients for ``session_id`` (optionally of one role)."""
        return sum(
            1
            for info in self.clients.values()
            if info.session_id == session_id and (role is None or info.role == role)
        )

    async def send_session(self, session_id: str, message: str, role: Optional[str] = None) -> int:
        """
        Queue a message for all clients of a session ID. Never waits for any socket.

        Returns
        -------
        int
            The number of clients the message was queued for (command lane:
            delivered in order unless the client is dropped). Delivery to the
            page is confirmed by the page's own ACK, not by this count.
        """
        return self.send_session_nowait(session_id, message, role=role)

    async def client_summary(self) -> list[dict]:
        """
        Compact snapshot of connected clients (role + session) for diagnostics.
        """
        return [
            {
                "role": info.role,
                "session_id": info.session_id,
                "browser_session_id": info.browser_session_id,
                "connection_generation": info.connection_generation,
            }
            for info in self.clients.values()
        ]

    async def count(self) -> int:
        """
        Count the number of active clients.
        """
        return len(self.clients)


async def broadcast_typed(
    manager,
    message: str,
    *,
    kind: str = "event",
    key: Optional[str] = None,
    exclude_roles: Iterable[str] = (),
) -> None:
    """Queue ``message`` with a policy on a ``WSClientManager``; plain ``broadcast`` otherwise.

    Callers on the acquisition/timing path use this so the real manager gets
    the frame/status policy while test doubles with ``broadcast(message)``
    keep working."""
    if isinstance(manager, WSClientManager):
        manager.broadcast_nowait(message, kind=kind, key=key, exclude_roles=exclude_roles)
    else:
        await manager.broadcast(message)
