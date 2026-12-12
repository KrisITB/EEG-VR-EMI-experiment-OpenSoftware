"""Log-only event-loop lag probe (task 2, -approved).

A small asyncio task, started with the live server, that sleeps for a short
tick and measures how late it woke. When the loop lagged by
``DEFAULT_LAG_WARN_S`` or more it logs one WARNING naming the asyncio tasks
present at that moment, each with its top coroutine frame, so a future
"EEG stream reader paused" can be traced to whatever held the loop.

It is a diagnostic only. It writes log records and nothing else: no run
record, no study file, no acquisition state; it passes or refuses nothing and
is not read by any scientific path. Cost: one wake-up per tick (100 ms).

Realign B1: a small watchdog thread beside the task watches the probe's heartbeat. When the heartbeat
is overdue by ``warn_s`` (the loop is held right now), it logs one WARNING per held episode with the top
frames of every Python thread (``sys._current_frames()``: thread name, function, file:line), so the
worker threads competing with the loop can be named during a Run. No dependency, no file written.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import traceback
from typing import Optional

from eeg.app_runtime.shared import logger as _default_logger

DEFAULT_TICK_S = 0.1
DEFAULT_LAG_WARN_S = 0.5
_MAX_TASKS_LISTED = 40
PROBE_TASK_NAME = "eeg-loop-lag-probe"
WATCHDOG_THREAD_NAME = "eeg-loop-lag-watchdog"
THREAD_DUMP_MARKER = "Event loop held: thread dump"
_FRAMES_PER_THREAD = 4
_MIN_DUMP_INTERVAL_S = 5.0


def describe_threads(frames_per_thread: int = _FRAMES_PER_THREAD) -> str:
    """Every Python thread with its innermost frames, innermost last (read-only)."""

    names = {thread.ident: thread.name for thread in threading.enumerate()}
    parts = []
    for ident, frame in sorted(sys._current_frames().items(), key=lambda item: names.get(item[0], "")):
        if names.get(ident) == WATCHDOG_THREAD_NAME:
            continue
        stack = traceback.extract_stack(frame, limit=frames_per_thread)
        where = " > ".join(
            f"{item.name} {item.filename.rsplit('/', 1)[-1]}:{item.lineno}" for item in stack
        )
        parts.append(f"{names.get(ident, f'thread-{ident}')} [{where}]")
    return "; ".join(parts) or "none"


def _describe_task(task: asyncio.Task) -> str:
    name = task.get_name()
    try:
        frames = task.get_stack(limit=1)
    except Exception:  # noqa: BLE001 - a description must never fail the probe
        frames = []
    if frames:
        code = frames[-1].f_code
        return f"{name} [{code.co_name} {code.co_filename.rsplit('/', 1)[-1]}:{frames[-1].f_lineno}]"
    coro = task.get_coro()
    qualname = getattr(coro, "__qualname__", None) or type(coro).__name__
    return f"{name} [{qualname}]"


class LoopLagProbe:
    """Logs a WARNING whenever the running event loop lags by ``warn_s`` or more."""

    def __init__(
        self,
        *,
        tick_s: float = DEFAULT_TICK_S,
        warn_s: float = DEFAULT_LAG_WARN_S,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.tick_s = float(tick_s)
        self.warn_s = float(warn_s)
        self._log = log or _default_logger
        self._task: Optional[asyncio.Task] = None
        self.max_lag_s = 0.0
        self.warning_count = 0
        self.thread_dump_count = 0
        self._beat = time.monotonic()
        self._watchdog: Optional[threading.Thread] = None
        self._watchdog_stop: Optional[threading.Event] = None

    @property
    def watchdog_running(self) -> bool:
        thread = self._watchdog
        return thread is not None and thread.is_alive()

    def _start_watchdog(self) -> None:
        if self.watchdog_running:
            return
        stop = threading.Event()
        self._watchdog_stop = stop
        self._beat = time.monotonic()
        self._watchdog = threading.Thread(
            target=self._watch, args=(stop,), name=WATCHDOG_THREAD_NAME, daemon=True
        )
        self._watchdog.start()

    def _stop_watchdog(self) -> None:
        stop, thread = self._watchdog_stop, self._watchdog
        self._watchdog_stop = self._watchdog = None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _watch(self, stop: threading.Event) -> None:
        dumped_for_beat = None
        last_dump = -_MIN_DUMP_INTERVAL_S
        while not stop.wait(self.tick_s):
            beat = self._beat
            overdue = time.monotonic() - beat - self.tick_s
            if overdue < self.warn_s or beat == dumped_for_beat:
                continue
            now = time.monotonic()
            if now - last_dump < _MIN_DUMP_INTERVAL_S:
                continue
            dumped_for_beat, last_dump = beat, now
            try:
                self.thread_dump_count += 1
                self._log.warning(
                    "%s: the event loop has been held for %.3f s so far. Threads now: %s",
                    THREAD_DUMP_MARKER,
                    overdue,
                    describe_threads(),
                )
            except Exception:  # noqa: BLE001 - the watchdog must never fail
                pass

    @property
    def running(self) -> bool:
        task = self._task
        return task is not None and not task.done() and not task.get_loop().is_closed()

    def start(self) -> None:
        """Start on the running loop (idempotent).

        The probe belongs to the loop that started it.  While that loop's probe
        is running, a start() from any loop is a no-op (in production there is
        one uvicorn loop per process, so this is simply idempotence).  A task
        left behind on a loop that has since closed is dropped and replaced.
        """

        if self.running:
            return
        self._task = asyncio.get_running_loop().create_task(self._run(), name=PROBE_TASK_NAME)
        self._start_watchdog()

    async def stop(self) -> None:
        """Stop and wait for the probe task (safe twice, or before start).

        only the loop that owns the task stops it. A stop from a
        different loop (a second app lifespan on its own loop, e.g. two test
        clients at once) never awaits that task -- awaiting a task across loops
        raises -- and leaves it to its owner's own stop. A task on a loop
        that has closed is simply forgotten.
        """

        task = self._task
        if task is None or task.done():
            self._task = None
            self._stop_watchdog()
            return
        owner = task.get_loop()
        if owner.is_closed():
            self._task = None
            self._stop_watchdog()
            return
        if owner is not asyncio.get_running_loop():
            return
        self._task = None
        self._stop_watchdog()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            self._beat = time.monotonic()
            started = loop.time()
            await asyncio.sleep(self.tick_s)
            self._beat = time.monotonic()
            lag_s = loop.time() - started - self.tick_s
            if lag_s > self.max_lag_s:
                self.max_lag_s = lag_s
            if lag_s >= self.warn_s:
                self._warn(lag_s)

    def _warn(self, lag_s: float) -> None:
        try:
            current = asyncio.current_task()
            tasks = [t for t in asyncio.all_tasks() if t is not current]
            tasks.sort(key=lambda t: t.get_name())
            described = [_describe_task(t) for t in tasks[:_MAX_TASKS_LISTED]]
            if len(tasks) > _MAX_TASKS_LISTED:
                described.append(f"... {len(tasks) - _MAX_TASKS_LISTED} more")
            self.warning_count += 1
            self._log.warning(
                "Event loop lag: the server's event loop was held for %.3f s "
                "(log bound %.1f s). Tasks at the time: %s",
                lag_s,
                self.warn_s,
                "; ".join(described) or "none",
            )
        except Exception:  # noqa: BLE001 - the probe must never take the loop down
            pass
