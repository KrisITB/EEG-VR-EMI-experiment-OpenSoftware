"""Copy-on-read tap onto the server's own single BrainFlow reader

**The bug this closes.** BrainFlow's ``get_board_data`` *consumes* the
ring buffer. While the board streams, the server's own poll loop
(``eeg.app_runtime.stream_service.EEGStreamService._run``) calls it every
poll interval (``DEFAULT_POLL_INTERVAL_S`` = 30 ms). A diagnostics capture
that calls ``board.get_board_data`` itself -- the operational-QC raw
window (``eeg.acquisition.operational_qc_live_sample``) did (and the
seven-change collector, retired) -- competes with that loop for the same buffer and, after a 60 s wait, finds
only what arrived since the loop's last poll: on the real Cyton+Daisy,
``0 samples`` (hardware sessions 4 and 5).

**The fix.** There is one reader: the stream loop. A capture opens a
:class:`RawStreamTap` on the stream service; the loop hands every array it
drains to each open tap as a copy, and the capture reads from the tap
instead of the board. :class:`TappedBoardManager` presents that tap behind
the same ``board_manager.board.get_board_data`` call the capture
already makes, so its windowing, trimming, refusal and board-time logic is
unchanged -- only where the rows come from changes. Every row keeps its
full multi-row BrainFlow shape (EEG rows, footer/AUX ``other_channels``,
package counter, timestamp row), exactly as the board returned it.

**Refuse, never fabricate.** A tap never pads, repeats or synthesises a
row. It is *interrupted* -- and every later read raises
:class:`RawStreamTapInterrupted` -- when the stream loop's signal state
leaves ``NORMAL_EEG`` (an impedance check pauses and restarts the stream),
when the stream generation changes, when the stream service stops, or when
the tap's own bound (:data:`DEFAULT_TAP_MAX_SAMPLES`) would be exceeded. A
capture window that spans any of those is therefore refused rather than
stitched together across a discontinuity.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import numpy as np

#: Upper bound on rows a tap holds between two reads. The longest reader
#: today waits one dwell (60 s) or one operational-QC window
#: between reads; ten minutes at 250 SPS is a generous, explicit memory
#: bound, never an open-ended buffer.
DEFAULT_TAP_MAX_SAMPLES = 250 * 600


class RawStreamTapInterrupted(RuntimeError):
    """The tap's window is no longer one continuous stream -- the capture
    that owns it must refuse."""


class RawStreamTap:
    """One capture's subscription to the stream loop's drained arrays."""

    def __init__(self, *, label: str, max_samples: int = DEFAULT_TAP_MAX_SAMPLES) -> None:
        self.label = str(label)
        self.max_samples = int(max_samples)
        self._lock = threading.Lock()
        self._chunks: list[tuple[np.ndarray, float, float]] = []
        self._pending = 0
        self._rows_seen: int | None = None
        self._generation: int | None = None
        self._interrupted: str | None = None
        self._closed = False
        self.total_samples_fed = 0

    # -- producer side (the stream loop) -----------------------------------

    def feed(
        self,
        data: Any,
        *,
        signal_state: str,
        stream_generation: int,
        arrival_monotonic_s: float | None = None,
        arrival_wall_s: float | None = None,
    ) -> None:
        """Called by the stream loop with each array it drained. Stores a
        copy; never mutates ``data``."""

        with self._lock:
            if self._closed or self._interrupted is not None:
                return
            if signal_state != "NORMAL_EEG":
                self._interrupted = (
                    f"stream signal state changed to {signal_state!r} during "
                    f"the {self.label} capture window"
                )
                return
            if self._generation is None:
                self._generation = int(stream_generation)
            elif int(stream_generation) != self._generation:
                self._interrupted = (
                    "stream generation changed during the "
                    f"{self.label} capture window "
                    f"({self._generation} -> {int(stream_generation)})"
                )
                return
            array = np.asarray(data)
            if array.ndim != 2 or array.shape[1] == 0:
                return
            if self._pending + array.shape[1] > self.max_samples:
                self._interrupted = (
                    f"{self.label} capture tap exceeded its bound of "
                    f"{self.max_samples} unread samples"
                )
                return
            self._chunks.append((
                np.array(array, dtype=float, copy=True),
                float(arrival_monotonic_s if arrival_monotonic_s is not None else time.monotonic()),
                float(arrival_wall_s if arrival_wall_s is not None else time.time()),
            ))
            self._pending += int(array.shape[1])
            self._rows_seen = int(array.shape[0])
            self.total_samples_fed += int(array.shape[1])

    def interrupt(self, reason: str) -> None:
        with self._lock:
            if self._interrupted is None and not self._closed:
                self._interrupted = str(reason)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._chunks.clear()
            self._pending = 0

    # -- consumer side (the capture) ----------------------------------------

    @property
    def interrupted(self) -> str | None:
        return self._interrupted

    @property
    def pending_samples(self) -> int:
        with self._lock:
            return self._pending

    def pop_chunks(self) -> list[tuple[np.ndarray, float, float]]:
        """Everything fed since the last read, as ``(array, arrival
        monotonic, arrival wall)`` triples. Raises
        :class:`RawStreamTapInterrupted` once the tap is interrupted."""

        with self._lock:
            if self._interrupted is not None:
                raise RawStreamTapInterrupted(
                    f"{self._interrupted} -- refusing to capture across a "
                    "stream discontinuity"
                )
            chunks = self._chunks
            self._chunks = []
            self._pending = 0
            return chunks

    def get_board_data(self, *, min_rows: int = 0) -> np.ndarray:
        """``get_board_data`` semantics over the tap: every row fed since
        the last read, concatenated, and the tap emptied."""

        chunks = self.pop_chunks()
        if not chunks:
            rows = max(int(self._rows_seen or 0), int(min_rows))
            return np.zeros((rows, 0), dtype=float)
        return np.concatenate([chunk for chunk, _mono, _wall in chunks], axis=1)


class _TapBoardView:
    """Stands in for ``board_manager.board`` inside a capture: reads come
    from the tap, never from BrainFlow's ring buffer."""

    def __init__(self, tap: RawStreamTap, *, min_rows: int) -> None:
        self._tap = tap
        self._min_rows = int(min_rows)

    def get_board_data(self) -> np.ndarray:
        return self._tap.get_board_data(min_rows=self._min_rows)


class TappedBoardManager:
    """``board_manager`` proxy whose ``.board.get_board_data`` reads the
    tap; every other attribute (``sample_rate``, ``eeg_channels``,
    ``board_id``, ...) is the real manager's."""

    def __init__(self, board_manager: Any, tap: RawStreamTap) -> None:
        object.__setattr__(self, "_bfm", board_manager)
        object.__setattr__(self, "raw_stream_tap", tap)
        eeg_rows = [int(v) for v in (getattr(board_manager, "eeg_channels", None) or ())]
        min_rows = (max(eeg_rows) + 1) if eeg_rows else 0
        object.__setattr__(self, "board", _TapBoardView(tap, min_rows=min_rows))

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_bfm"), name)


def stream_is_polling(stream_service: Any) -> bool:
    probe = getattr(stream_service, "is_polling", None)
    if probe is None:
        return False
    return bool(probe() if callable(probe) else probe)


@contextmanager
def live_capture_source(
    board_manager: Any,
    stream_service: Any,
    *,
    label: str,
) -> Iterator[Any]:
    """Yield the object a capture should read from.

    While the stream service is polling the board it is the one reader, so
    the capture gets a :class:`TappedBoardManager` over a fresh tap (closed
    on exit). When nothing is polling, the capture is itself the only
    reader and reads the board directly, exactly as before.
    """

    if stream_service is None or not stream_is_polling(stream_service):
        yield board_manager
        return
    tap = stream_service.open_raw_tap(label=label)
    try:
        yield TappedBoardManager(board_manager, tap)
    finally:
        stream_service.close_raw_tap(tap)


__all__ = [
    "DEFAULT_TAP_MAX_SAMPLES",
    "RawStreamTap",
    "RawStreamTapInterrupted",
    "TappedBoardManager",
    "live_capture_source",
    "stream_is_polling",
]
