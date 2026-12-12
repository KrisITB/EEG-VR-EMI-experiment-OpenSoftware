"""Log-only garbage-collection diagnostic (PM pm398), beside the event-loop lag probe.

Started with the live server, it logs one INFO line for every generation-2 (full) collection --
duration, objects collected and uncollectable, ``gc.get_count()`` before and after, and the thread
that ran it -- and one line a minute with the process resident memory (RSS) and ``gc.get_count()``,
so a held event loop or a paused reader can be set beside what the collector was doing.

It is a diagnostic only. It writes log records and nothing else; it changes no collector setting,
passes or refuses nothing and is not read by any scientific path.

The ``gc.callbacks`` hook runs inside the collection, in whichever thread triggered it, possibly
while that thread holds a logging or handler lock. So the hook takes no lock, does not log and does
not raise: it appends one tuple to a bounded deque. A small daemon thread writes the log, so the log
file work is not done on the event loop either. ``gc.get_count()`` returns the collector's trigger
counters, not a number of live objects: counting those needs a walk of the whole heap, which holds
the interpreter lock for its duration, so it is deliberately not done.
"""

from __future__ import annotations

import collections
import gc
import logging
import threading
import time
from typing import Optional

import psutil

from eeg.app_runtime.shared import logger as _default_logger

DEFAULT_DRAIN_S = 1.0
DEFAULT_REPORT_S = 60.0
DEFAULT_MAX_PENDING = 1000
FULL_GENERATION = 2
PROBE_THREAD_NAME = "eeg-gc-log"
COLLECTION_MARKER = "GC full collection"
MEMORY_MARKER = "GC memory"
_JOIN_TIMEOUT_S = 2.0


def _thread_name(ident: int) -> str:
    for thread in threading.enumerate():
        if thread.ident == ident:
            return thread.name
    return f"thread-{ident}"


class GcLogProbe:
    """Logs every generation-2 collection and, once a minute, the process memory."""

    def __init__(
        self,
        *,
        drain_s: float = DEFAULT_DRAIN_S,
        report_s: float = DEFAULT_REPORT_S,
        max_pending: int = DEFAULT_MAX_PENDING,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.drain_s = float(drain_s)
        self.report_s = float(report_s)
        self._log = log or _default_logger
        # Bounded: if the writer falls behind, the oldest records go and the sequence number shows it.
        self._pending: collections.deque = collections.deque(maxlen=int(max_pending))
        self._open: Optional[tuple] = None  # (perf_counter, counts) of the full collection under way
        self._sequence = 0
        self._thread: Optional[threading.Thread] = None
        self._stop: Optional[threading.Event] = None

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> bool:
        """Register the hook and start the writer; ``False`` if it was already running.

        Only the caller that got ``True`` should call :meth:`stop` (two app lifespans in one
        process share the one global probe).
        """

        if self.running:
            return False
        self._open = None
        stop = threading.Event()
        thread = threading.Thread(target=self._run, args=(stop,), name=PROBE_THREAD_NAME, daemon=True)
        thread.start()
        self._stop, self._thread = stop, thread
        if self._on_gc not in gc.callbacks:
            gc.callbacks.append(self._on_gc)
        return True

    def stop(self) -> None:
        """Remove the hook and end the writer, which first logs what is pending (safe twice)."""

        if self._on_gc in gc.callbacks:
            gc.callbacks.remove(self._on_gc)
        stop, thread = self._stop, self._thread
        self._stop = self._thread = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=_JOIN_TIMEOUT_S)

    def _on_gc(self, phase: str, info: dict) -> None:
        """``gc.callbacks`` hook: record only. No logging, no lock, never raises."""

        try:
            if info["generation"] != FULL_GENERATION:
                return
            if phase == "start":
                self._open = (time.perf_counter(), gc.get_count())
            elif phase == "stop":
                ended = time.perf_counter()
                opened, self._open = self._open, None
                if opened is None:
                    return
                self._sequence += 1
                self._pending.append((
                    self._sequence,
                    time.time(),
                    ended - opened[0],
                    info["collected"],
                    info["uncollectable"],
                    opened[1],
                    gc.get_count(),
                    threading.get_ident(),  # lock-free, unlike threading.current_thread()
                ))
        except BaseException:  # noqa: BLE001 - nothing may escape into the collector
            pass

    def drain(self) -> None:
        """Write one log line for each recorded collection."""

        while True:
            try:
                record = self._pending.popleft()
            except IndexError:
                return
            try:
                sequence, ended_at, took_s, collected, uncollectable, before, after, ident = record
                self._log.info(
                    "%s #%d ended %s,%03d: took %.1f ms, collected %d, uncollectable %d, "
                    "gc count before %s after %s, thread %s",
                    COLLECTION_MARKER,
                    sequence,
                    time.strftime("%H:%M:%S", time.localtime(ended_at)),
                    int(ended_at % 1 * 1000),
                    took_s * 1000.0,
                    collected,
                    uncollectable,
                    before,
                    after,
                    _thread_name(ident),
                )
            except Exception:  # noqa: BLE001 - the diagnostic must never fail
                pass

    def _report_memory(self) -> None:
        try:
            try:
                rss = f"{psutil.Process().memory_info().rss / (1024 * 1024):.1f} MiB"
            except Exception:  # noqa: BLE001
                rss = "unavailable"
            self._log.info(
                "%s: RSS %s, gc count %s, full collections since start %d",
                MEMORY_MARKER,
                rss,
                gc.get_count(),
                self._sequence,
            )
        except Exception:  # noqa: BLE001 - the diagnostic must never fail
            pass

    def _run(self, stop: threading.Event) -> None:
        next_report = time.monotonic()  # one line at start, as the baseline
        while True:
            if time.monotonic() >= next_report:
                self._report_memory()
                next_report = time.monotonic() + self.report_s
            stopping = stop.wait(min(self.drain_s, self.report_s))
            self.drain()
            if stopping:
                return
