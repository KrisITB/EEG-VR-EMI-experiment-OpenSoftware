"""Record-only live sample counter of the real Cyton+Daisy (pm256).

BrainFlow's package channel (the board's sample counter, an unsigned byte)
reaches the stream service on the real board with every live row; it was never
saved. This module summarises it per Run into ``derived/live_sample_counter.v1.json``:
the number of rows, the measured stride (the real Cyton+Daisy steps by 2 per
16-channel row; it is measured, never assumed), a histogram of every step, and
one gap event for each step that is not the stride, with the number of lost
rows it implies (``(step - stride) / stride`` when that is a whole number, else
``None``).

A stretch of live rows that is not ``NORMAL_EEG`` (railed, lead-off, ...) is not
counted, and it BREAKS the counter sequence (E9): the first counter after it starts a
new sequence instead of being stepped from the last counter before it, so the rows
skipped while the signal was not normal are never reported as a gap. Each break is
counted (``sequence_breaks``).

RECORD ONLY. Nothing here is a QC gate, exclusion, limit or analysis input. It
never feeds the recording-integrity packet-gap logic (``recording_integrity.py``,
which feeds the discontinuity counts): on the real board that logic still sees no
counter, exactly as before. The record goes beside the Run's other derived records,
never into ``raw/`` (every ``raw/`` file is hashed into the raw inventory at Run
stop). It is written when the Run's recording stops (and rewritten once a minute
while the Run records, with ``final: false``); on the emulator it is
``not_evaluated`` with the reason ``emulator``. Nothing here ever raises into
acquisition.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Iterable

from .io import atomic_write_json

logger = logging.getLogger("eeg-vr-emi")

LIVE_SAMPLE_COUNTER_SCHEMA: Final[str] = "live_sample_counter.v1"
LIVE_SAMPLE_COUNTER_RELATIVE: Final[tuple[str, ...]] = ("derived", "live_sample_counter.v1.json")
COUNTER_MODULUS: Final[int] = 256
#: steps buffered before the stride is fixed as their most common value
STRIDE_SAMPLE_STEPS: Final[int] = 64
#: at most this many gap events are listed; the rest are counted
MAX_GAP_EVENTS: Final[int] = 10_000
#: while a Run records, the record is rewritten (``final: false``) every this many rows
#: (one minute of live rows), so a server that ends mid-Run still leaves a record
INTERIM_WRITE_ROWS: Final[int] = 125 * 60


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def emulator_not_evaluated(run_id: str | None) -> dict:
    return {
        "schema_version": LIVE_SAMPLE_COUNTER_SCHEMA,
        "record_only": True,
        "run_id": run_id,
        "status": "not_evaluated",
        "reason": "emulator",
        "computed_at": _now(),
    }


class LiveSampleCounter:
    """Accumulate one Run's live counters, chunk by chunk (chunking never changes the record)."""

    def __init__(self, *, run_id: str | None) -> None:
        self.run_id = run_id
        self._rows = 0
        self._last: int | None = None
        self._histogram: Counter[int] = Counter()
        self._stride: int | None = None
        self._pending: list[tuple[int, int]] = []  # (row_index, step) before the stride is fixed
        self._events: list[dict] = []
        self._events_not_listed = 0
        self._invalid = 0
        self._breaks = 0

    @property
    def rows(self) -> int:
        return self._rows

    def _event(self, row_index: int, step: int) -> None:
        stride = int(self._stride or 0)
        excess = step - stride
        lost = excess // stride if stride and excess > 0 and excess % stride == 0 else None
        if len(self._events) < MAX_GAP_EVENTS:
            self._events.append({"row_index": row_index, "step": step, "lost_rows_estimate": lost})
        else:
            self._events_not_listed += 1

    def _fix_stride(self) -> None:
        counts = Counter(step for _, step in self._pending)
        # the most common step; a tie goes to the smaller step
        self._stride = min(counts, key=lambda step: (-counts[step], step)) if counts else None
        for row_index, step in self._pending:
            if step != self._stride:
                self._event(row_index, step)
        self._pending = []

    def break_sequence(self) -> None:
        """A stretch of rows that is not counted (not NORMAL_EEG): the next counter starts a
        new sequence, so the stretch is never read as a gap (E9)."""

        if self._last is not None:
            self._breaks += 1
        self._last = None

    def observe(self, counters: Iterable[object]) -> None:
        for value in counters:
            try:
                counter = int(value) % COUNTER_MODULUS
            except (TypeError, ValueError):
                self._invalid += 1
                self._rows += 1
                self._last = None
                continue
            row_index = self._rows
            self._rows += 1
            if self._last is not None:
                step = (counter - self._last) % COUNTER_MODULUS
                self._histogram[step] += 1
                if self._stride is None:
                    self._pending.append((row_index, step))
                    if len(self._pending) >= STRIDE_SAMPLE_STEPS:
                        self._fix_stride()
                elif step != self._stride:
                    self._event(row_index, step)
            self._last = counter

    def record(self) -> dict:
        """The record so far (does not change the accumulator)."""

        stride, pending, events = self._stride, list(self._pending), list(self._events)
        not_listed = self._events_not_listed
        if stride is None and pending:
            self._fix_stride()
        result = {
            "schema_version": LIVE_SAMPLE_COUNTER_SCHEMA,
            "record_only": True,
            "run_id": self.run_id,
            "status": "evaluated" if self._rows else "not_evaluated",
            "reason": None if self._rows else "no live rows",
            "source": "brainflow_package_channel",
            "counter_modulus": COUNTER_MODULUS,
            "rows": self._rows,
            "invalid_counter_rows": self._invalid,
            "sequence_breaks": self._breaks,
            "expected_stride": self._stride,
            "step_histogram": {str(step): count for step, count in sorted(self._histogram.items())},
            "gap_events": list(self._events),
            "gap_events_not_listed": self._events_not_listed,
            "lost_rows_estimate_total": sum(
                item["lost_rows_estimate"] or 0 for item in self._events
            ),
            "computed_at": _now(),
        }
        # restore: ``record`` is a read
        self._stride, self._pending, self._events = stride, pending, events
        self._events_not_listed = not_listed
        return result


def write_live_sample_counter(attempt_dir: str | Path, record: dict) -> Path:
    path = Path(attempt_dir).joinpath(*LIVE_SAMPLE_COUNTER_RELATIVE)
    atomic_write_json(path, record)
    return path


class LiveSampleCounterTracker:
    """Follows the stream service's active recording; writes the record when it stops.

    ``observe`` is called once per live chunk with the recording's writer (any object
    whose identity marks one Run's recording; ``None`` when nothing records). When the
    writer changes or goes away, the previous Run's record is written. Never raises.
    """

    def __init__(self) -> None:
        self._writer: object | None = None
        self._attempt_dir: Path | None = None
        self._counter: LiveSampleCounter | None = None
        self._emulator_run: str | None = None
        self._emulator = False

    def _switch(self, writer, attempt_dir, run_id, *, emulator: bool) -> None:
        if writer is self._writer and writer is not None:
            return
        self.finish()
        if writer is None or attempt_dir is None:
            return
        self._writer = writer
        self._attempt_dir = Path(attempt_dir)
        self._emulator = emulator
        self._emulator_run = run_id
        self._counter = None if emulator else LiveSampleCounter(run_id=run_id)

    def observe(self, *, writer, attempt_dir, run_id, counters, normal: bool = True) -> None:
        """``normal`` is False for a chunk that is not NORMAL_EEG: its counters are not
        counted and the counter sequence is broken there (E9)."""

        try:
            self._switch(writer, attempt_dir, run_id, emulator=False)
            if self._counter is not None and writer is not None and not normal:
                self._counter.break_sequence()
                return
            if self._counter is not None and writer is not None:
                before = self._counter.rows
                self._counter.observe(counters)
                if self._counter.rows // INTERIM_WRITE_ROWS > before // INTERIM_WRITE_ROWS:
                    write_live_sample_counter(self._attempt_dir, self._counter.record() | {"final": False})
        except Exception as exc:  # noqa: BLE001 -- record only: never reaches acquisition
            logger.error("live sample counter observe failed (ignored): %s", exc)

    def observe_emulator(self, *, writer, attempt_dir, run_id) -> None:
        try:
            self._switch(writer, attempt_dir, run_id, emulator=True)
        except Exception as exc:  # noqa: BLE001
            logger.error("live sample counter observe failed (ignored): %s", exc)

    def finish(self) -> None:
        """Write the current Run's record (if any) and forget it. Never raises."""

        attempt, counter, emulator = self._attempt_dir, self._counter, self._emulator
        run_id = self._emulator_run
        self._writer = self._attempt_dir = self._counter = None
        self._emulator, self._emulator_run = False, None
        if attempt is None:
            return
        try:
            record = emulator_not_evaluated(run_id) if emulator or counter is None else counter.record()
            write_live_sample_counter(attempt, record | {"final": True})
        except Exception as exc:  # noqa: BLE001
            logger.error("live sample counter record could not be written for %s (ignored): %s", attempt, exc)


__all__ = [
    "LIVE_SAMPLE_COUNTER_RELATIVE",
    "LIVE_SAMPLE_COUNTER_SCHEMA",
    "LiveSampleCounter",
    "LiveSampleCounterTracker",
    "emulator_not_evaluated",
    "write_live_sample_counter",
]
