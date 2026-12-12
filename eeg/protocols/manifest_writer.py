"""One ordered writer thread for a Run's whole-manifest rewrites.

During a Run the conductor rewrites the whole ``protocol_runtime.json`` (4-7 MB
by the end of a Run) seven to nine times per epoch. The rewrite was made on the
server's event loop: encode, write, ``fsync`` and atomic replace. Under I/O load
the ``fsync`` alone held the loop for 0.5-1.1 s (campaign).

The split, as reviewed in P7:

* The caller (the event loop) still takes the snapshot: the manifest is encoded
  to bytes on the caller's thread, by the same call, in the same order, so the
  bytes are exactly the ones the synchronous path would have written at that
  point (``eeg.acquisition.io.json_payload_bytes``).
* One writer thread does write, ``fsync`` and atomic replace
  (``eeg.acquisition.io.atomic_write_bytes``), strictly in submission order.
* Payloads that have not started yet are coalesced: a new payload for the same
  file replaces the queue's LAST entry when that entry is a payload for the same
  file, so only the newest pending payload is written. Order per file is kept
  exactly (a later read-modify-write of the file is never overtaken), and the
  final bytes on disk are the last submitted payload, as before.
* ``write`` submits and waits for its own entry, so everything submitted before
  it is on disk first and its own error is raised to it, as before.
* ``call`` runs a read-modify-write of the file on the writer thread in the
  same order (the SD status callback's patch) and returns its result or raises
  its own error.
* ``drain`` waits until nothing is queued or in flight.

Errors (P7b fix round). A payload nobody waits for (``submit``)
can only fail after its caller has returned. The failure is logged at once and
KEPT FOR ITS FILE (one per path, the first), with the UTC time it happened.
The writer itself never raises a kept failure: ``submit``, ``write``, ``call``
and ``drain`` neither raise nor clear it. Only ``take_failure(path)`` returns
and clears it, and only ``failure(path)`` reads it. The owner of the file (the
Run, ``ProtocolRunManager``) decides what a kept failure means: it records it in
that Run's manifest and ends that Run aborted, so a failure of Run A's file can
never reach Run B, and a best-effort call site cannot swallow it.
A waited-for entry's own error (``write``/``call``) goes to its waiter only.

Durability: a crash can now also lose the pending payloads (at most the newest
one per file, coalesced) that a synchronous writer would already have written;
the previous complete file stays on disk (atomic replace), as before.

The thread is not a daemon and exits when the queue is empty, so interpreter
exit waits for pending manifest bytes, as it waited for a synchronous write.
The thread is started before an entry is queued (a failed start queues
nothing), and its completion step always runs, also on ``BaseException``, so a
waiter is always released.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from eeg.acquisition.io import atomic_write_bytes

logger = logging.getLogger(__name__)

THREAD_NAME = "manifest-writer"


@dataclass(frozen=True)
class KeptFailure:
    """A failed payload that nobody waited for: the error, its file, when (UTC)."""

    path: Path
    error: BaseException
    failed_at: str


@dataclass(eq=False)
class _Entry:
    path: Path
    payload: Optional[bytes] = None
    fn: Optional[Callable[[], Any]] = None
    waiters: int = 0
    done: bool = False
    error: Optional[BaseException] = None
    result: Any = None
    started: bool = field(default=False)


class OrderedManifestWriter:
    """One ordered, coalescing FIFO writer thread (see the module docstring)."""

    def __init__(self, write_bytes: Callable[[Path, bytes], None] = atomic_write_bytes) -> None:
        self._write_bytes = write_bytes
        self._cond = threading.Condition()
        self._queue: deque[_Entry] = deque()
        self._in_flight: Optional[_Entry] = None
        self._thread: Optional[threading.Thread] = None
        self._failures: dict[Path, KeptFailure] = {}
        #: diagnostics: payloads written and payloads replaced before they started
        self.written = 0
        self.coalesced = 0

    # ------------------------------------------------------------------ callers

    def submit(self, path: str | Path, payload: bytes) -> None:
        """Queue ``payload`` for ``path`` and return at once (event-loop callers)."""

        with self._cond:
            self._enqueue_locked(Path(path), payload=bytes(payload))

    def write(self, path: str | Path, payload: bytes) -> None:
        """Queue ``payload`` and wait until it (or a newer payload that replaced it) is on disk."""

        with self._cond:
            entry = self._enqueue_locked(Path(path), payload=bytes(payload), wait=True)
            self._wait_locked(entry)
        if entry.error is not None:
            raise entry.error

    def call(self, path: str | Path, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` (a read-modify-write of ``path``) on the writer thread, in order; wait."""

        with self._cond:
            entry = self._enqueue_locked(Path(path), fn=fn, wait=True)
            self._wait_locked(entry)
        if entry.error is not None:
            raise entry.error
        return entry.result

    def drain(self) -> None:
        """Wait until nothing is queued or in flight. Never raises a kept failure."""

        with self._cond:
            if threading.current_thread() is self._thread:
                raise RuntimeError("OrderedManifestWriter cannot drain from its own thread")
            while self._queue or self._in_flight is not None:
                self._cond.wait()

    def failure(self, path: str | Path) -> Optional[KeptFailure]:
        """The kept failure for ``path`` (not cleared), or None."""

        with self._cond:
            return self._failures.get(Path(path))

    def take_failure(self, path: str | Path) -> Optional[KeptFailure]:
        """Return and clear the kept failure for ``path``, or None."""

        with self._cond:
            return self._failures.pop(Path(path), None)

    def pending(self) -> int:
        with self._cond:
            return len(self._queue) + (1 if self._in_flight is not None else 0)

    # ------------------------------------------------------------------ internals

    def _enqueue_locked(self, path: Path, *, payload: Optional[bytes] = None,
                        fn: Optional[Callable[[], Any]] = None, wait: bool = False) -> _Entry:
        if self._thread is None:
            # start first; the new thread blocks on self._cond until we
            # release it, so it always finds the entry queued below. If the
            # start fails nothing is queued and nothing is left half set.
            thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=False)
            thread.start()
            self._thread = thread
        tail = self._queue[-1] if self._queue else None
        if payload is not None and tail is not None and tail.payload is not None and tail.path == path:
            # Not started yet (in-flight entries are no longer in the queue): newest payload wins.
            tail.payload = payload
            self.coalesced += 1
            entry = tail
        else:
            entry = _Entry(path=path, payload=payload, fn=fn)
            self._queue.append(entry)
        if wait:
            entry.waiters += 1
        return entry

    def _wait_locked(self, entry: _Entry) -> None:
        if threading.current_thread() is self._thread:
            raise RuntimeError("OrderedManifestWriter cannot wait on itself")
        while not entry.done:
            self._cond.wait()

    def _run(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                with self._cond:
                    if not self._queue:
                        # Under the same lock as the check: a submit after this
                        # sees no thread and starts a new one.
                        self._thread = None
                        self._cond.notify_all()
                        return
                    entry = self._queue.popleft()
                    entry.started = True
                    self._in_flight = entry
                error: Optional[BaseException] = None
                result: Any = None
                try:
                    if entry.fn is not None:
                        result = entry.fn()
                    else:
                        self._write_bytes(entry.path, entry.payload)
                except BaseException as exc:  # noqa: BLE001 - handed to a waiter or kept
                    error = exc
                finally:
                    self._complete(entry, result, error)
        finally:
            # Only on an abnormal exit is this thread still registered; a normal
            # exit already cleared it above (and a newer thread may own the queue).
            with self._cond:
                if self._thread is me:
                    self._thread = None
                    self._in_flight = None
                    # Nothing queued may wait for a thread that is gone.
                    ended = RuntimeError("The manifest writer thread ended unexpectedly")
                    while self._queue:
                        orphan = self._queue.popleft()
                        orphan.error, orphan.done = ended, True
                        if orphan.waiters == 0:
                            self._failures.setdefault(orphan.path, KeptFailure(
                                path=orphan.path, error=ended,
                                failed_at=datetime.now(timezone.utc).isoformat(),
                            ))
                    self._cond.notify_all()

    def _complete(self, entry: _Entry, result: Any, error: Optional[BaseException]) -> None:
        with self._cond:
            try:
                entry.result = result
                entry.error = error
                if entry.fn is None and error is None:
                    self.written += 1
                if error is not None and entry.waiters == 0:
                    failure = KeptFailure(
                        path=entry.path, error=error,
                        failed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    self._failures.setdefault(entry.path, failure)
                    logger.error(
                        "Run manifest write failed on the writer thread: %s: %s: %s "
                        "(kept for this file; the Run records it and ends aborted)",
                        entry.path, type(error).__name__, error, exc_info=error,
                    )
            finally:
                entry.done = True
                self._in_flight = None
                self._cond.notify_all()
