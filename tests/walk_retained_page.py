"""STUB-15 (retained half): the headset page's retained-window evidence, as the page sends it.

The operator walk (tests/test_operator_walk_gate.py ``install_walk_refresh_page``) stands in for
the headset page. Its first half answers ``quest_refresh_request.v1`` with the verification
evidence. This module is the second half: what the real page sends WHILE a retained window is
open and when it closes. Without it the stand-in sends nothing during the window, and since
R-05 (PR #632) the coordinator correctly labels a silent window ``incomplete``; two in a row
escalate to a Run abort -- a failure of the stand-in, not of the product.

Mirrored page behaviour (lane R-05b, 2026-11-13; cite these when the page changes):

* ``static/vr.html`` ``ws.onmessage``: ``quest_refresh_state.v1`` sets ``refreshRetainedActive``
  from ``QuestRefreshEvidence.retainedWindowOpen(data)`` (``static/vr_refresh.js``; pm297 F2:
  open while ``active``, and while ``failed`` with ``retained_started_at`` set and no
  ``retained_ended_at``) (no closing marker on that path);
  ``quest_refresh_adherence.v1`` does the same, and on an active -> not-active transition calls
  ``closeRetainedWindow()`` (closing flush, then the ``retained_window_closed`` marker),
  otherwise ``flushCallbacks()`` when not active.
* ``static/vr.html`` ``ws.onopen``: ``setInterval(..., 500)`` sends
  ``retainedEvidence(browserLifecycleEvidence())`` while ``refreshRetainedActive``.
* ``static/vr_refresh.js`` ``retainedEvidence``: ``retained_passive`` with the lifecycle fields,
  ``observed_nominal_rate_hz`` and ``callback_stopped`` (no callback for > 1000 ms).
* ``static/vr_aframe.js`` ``stimulus-timer.tick`` -> ``recordCallback`` every XR frame;
  ``static/vr_refresh.js`` ``recordCallback`` flushes a ``callback_chunk`` when
  ``maximumTimestampsPerChunk`` (256) timestamps are pending. The 250 ms flush timer is cleared
  by ``finalizeWindow``, so inside a retained window chunks go out only at 256 and at close.

Nothing here judges evidence: every event goes through the real
``RefreshCoordinator.ingest_browser_evidence``.

Clocks (v6, D-161/D-164; lane R port 2026-12-04): as on the real page, heartbeats, the open
receipt and the close marker carry the page clock (``performance.now()``; here ``page_clock``,
real monotonic time by default, a test clock in the unit tests), which runs on across windows.
The frames are on the A-Frame scene clock, ``SCENE_BEHIND_PAGE_MS`` behind it
(``static/vr_aframe.js``, measured 294-308 ms), evenly spaced at the verified rate up to the
page's "now"; each chunk reports ``frame_clock_offset_ms`` as the real page does (page time at
the flush minus the chunk's last frame). Before this port the stand-in used its frame clock as
the page clock and restarted it at every window, which the v6 rule rightly cannot map.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Optional

# static/vr.html: setInterval(() => { if(refreshRetainedActive) ...retainedEvidence(...) }, 500)
PAGE_RETAINED_INTERVAL_S = 0.5
# static/vr_refresh.js DEFAULTS.maximumTimestampsPerChunk
PAGE_MAX_TIMESTAMPS_PER_CHUNK = 256
# static/vr_aframe.js: frame timestamps run on the scene clock, this far behind performance.now()
SCENE_BEHIND_PAGE_MS = 300.0

def retained_window_open(data: dict[str, Any]) -> bool:
    """Mirror of ``static/vr_refresh.js`` ``retainedWindowOpen`` (pm297 F2)."""

    status = data.get("retained_adherence_status")
    if status == "active":
        return True
    return bool(status == "failed" and data.get("retained_started_at") and not data.get("retained_ended_at"))


Emit = Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[None]]


class WalkRetainedPage:
    """The page's retained-window state machine and its evidence, for one browser session."""

    def __init__(
        self, emit: Emit, *, autorun: bool = True, sleep=asyncio.sleep,
        page_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._emit = emit
        # performance.now() in ms; real monotonic time unless a test supplies its clock
        self._page_clock = page_clock or (lambda: time.monotonic() * 1000.0)
        self._autorun = autorun
        self._sleep = sleep
        self.active = False
        self.identity: Optional[dict[str, Any]] = None
        self.rate_hz: Optional[float] = None
        self.last_timestamp_ms: Optional[float] = None
        self.callback_index = 0
        self.pending: list[float] = []
        self._ticker: Optional[asyncio.Task] = None
        self._tasks: set[asyncio.Task] = set()

    def bind(self, identity: dict[str, Any], *, rate_hz: float, timestamps_ms: list[float]) -> None:
        """The page's ``handleRequest``: a new refresh identity and its verification frames."""

        self.identity = dict(identity)
        self.rate_hz = float(rate_hz)
        # The scene clock runs on; the retained frames continue from "now" on it (the
        # verification frames were the stand-in's first half and are not re-sent).
        scene_now = self._page_clock() - SCENE_BEHIND_PAGE_MS
        if self.last_timestamp_ms is None or self.last_timestamp_ms < scene_now:
            self.last_timestamp_ms = scene_now
        self.callback_index = len(timestamps_ms)
        self.pending = []

    # -- ws.onmessage ------------------------------------------------------------------------

    def on_message(self, message: str) -> None:
        """Mirror ``static/vr.html`` ws.onmessage for the two retained-state messages."""

        try:
            data = json.loads(message)
        except (TypeError, ValueError):
            return
        kind = data.get("type")
        if kind == "quest_refresh_state.v1":
            self._set_active(retained_window_open(data))
        elif kind == "quest_refresh_adherence.v1":
            was_active = self.active
            self._set_active(retained_window_open(data))
            if not self.active and was_active:
                self._spawn(self.close_retained_window())
            elif not self.active:
                self._spawn(self.flush_callbacks())

    def _set_active(self, active: bool) -> None:
        if active and not self.active:
            # v6 start-edge guard: the page stamps its receipt of the open message.
            self.open_received_ms = self._page_clock()
        self.active = bool(active)
        if self.active and self._autorun and (self._ticker is None or self._ticker.done()):
            self._ticker = asyncio.ensure_future(self._run_ticker())

    def _spawn(self, coro) -> None:
        # A page handles a message after the send that caused it; never inline in the sender.
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_ticker(self) -> None:
        while self.active:
            await self._sleep(PAGE_RETAINED_INTERVAL_S)
            if not self.active:
                return
            await self.tick()

    # -- page actions ------------------------------------------------------------------------

    async def tick(self, seconds: float = PAGE_RETAINED_INTERVAL_S) -> None:
        """One 500 ms interval: the frames rendered in it, then ``retainedEvidence``."""

        if self.identity is None or not self.rate_hz:
            return
        interval_ms = 1000.0 / self.rate_hz
        # the frames rendered up to the page's "now", on the scene clock
        scene_now = self._page_clock() - SCENE_BEHIND_PAGE_MS
        while float(self.last_timestamp_ms or 0.0) + interval_ms <= scene_now:
            self.last_timestamp_ms = float(self.last_timestamp_ms or 0.0) + interval_ms
            self.pending.append(self.last_timestamp_ms)
            if len(self.pending) >= PAGE_MAX_TIMESTAMPS_PER_CHUNK:
                await self.flush_callbacks()
        if self.active:
            await self._emit("retained_passive", {
                "document_visible": True, "immersive_session_active": True,
                "xr_callbacks_active": True, "scene_visual_state": "WHITE",
                "observed_nominal_rate_hz": self.rate_hz, "callback_stopped": False,
                # D-161: the page stamps each heartbeat with its own clock (performance.now()
                # in vr_refresh.js)
                "browser_monotonic_timestamp": self._page_clock(),
                "retained_open_received_page_ms": getattr(self, "open_received_ms", None),
                "evidence_provenance": "browser_retained_passive.v1",
            }, self.identity)

    async def flush_callbacks(self) -> None:
        if self.identity is None or not self.pending:
            return
        values = self.pending[:PAGE_MAX_TIMESTAMPS_PER_CHUNK]
        del self.pending[:PAGE_MAX_TIMESTAMPS_PER_CHUNK]
        start = self.callback_index
        self.callback_index += len(values)
        await self._emit("callback_chunk", {
            "callback_timestamps_ms": values, "callback_index_start": start,
            "callback_index_end": start + len(values) - 1,
            "browser_monotonic_timestamp": self._page_clock(),
            # as the page reports it: page time minus the frame timestamp (static/vr_refresh.js)
            "frame_clock_offset_ms": self._page_clock() - values[-1],
            "evidence_provenance": "webxr_animation_frame_callback.v1",
        }, self.identity)

    async def close_retained_window(self) -> None:
        if self.identity is None:
            return
        await self.flush_callbacks()
        await self._emit("retained_window_closed", {
            # v6 definition A: the window ends at the page's close marker timestamp
            "browser_monotonic_timestamp": self._page_clock(),
            "evidence_provenance": "browser_retained_window_closed.v1",
        }, self.identity)

    async def drain(self) -> None:
        """Let reactions to messages already received finish (tests)."""

        for _ in range(10):
            if not self._tasks:
                return
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        self.active = False
        tasks = [t for t in (self._ticker, *self._tasks) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
