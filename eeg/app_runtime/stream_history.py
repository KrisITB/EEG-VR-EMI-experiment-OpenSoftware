"""Compact, sample-bounded in-memory stream histories (PM pm398).

Two server-side buffers keep the recent stream for read-only consumers:

* :class:`StreamHistoryStore` -- the processed dashboard payloads served by
  ``GET /api/stream/history`` (stream refill after a tab resume, catch-up, step
  forward while paused, spectrogram replay).
* :class:`RawHistoryStore` -- the raw pre-notch samples with their continuity
  evidence, read by ``EEGStreamService.capture_raw_pre_notch_interval`` (the
  25 s Cyton-Daisy timing check) and ``raw_gap_summary`` (``/api/stream/gaps``).

Both used to hold every sample as Python objects (lists/tuples of floats, one
string per sample) and were capped by a CHUNK count, so the retained span and
the garbage collector's work grew with the read size. Both stores now keep
numpy arrays -- a few objects per block of chunks, none per sample -- and are
bounded by a SAMPLE count (``*_MAX_SAMPLES``: at least 30 minutes at the
board's 125 Hz, at least as long as the rig's measured chunk-capped span).

Readers get value-identical output: floats are stored as float64 (a Python
float is a float64, so the bits round-trip), ``None`` is kept as a flag rather
than a sentinel value, payload dict key order is preserved, and per-sample
identity strings are rebuilt from the stored coordinate exactly as they were
first formatted (``tests/test_stream_history_compact.py`` compares against the
replaced code).

Nothing here is recorded to disk, and nothing changes what the live websocket
sends or what any QC rule, marker or threshold sees.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import json
import logging
import math
import operator
import threading
import time
from itertools import chain
from typing import Any

import numpy as np

logger = logging.getLogger("eeg-vr-emi.stream_history")

#: Raw pre-notch history bound, in samples: 30 minutes at the Cyton-Daisy's 125 Hz.
#: The longest reader need is the 25 s timing-check window read just after its
#: recording ends; ``/api/stream/gaps`` without bounds summarises whatever is retained.
RAW_HISTORY_MAX_SAMPLES = 1800 * 125

#: Payload fields that hold per-sample rows; everything else in a payload is metadata.
HISTORY_ARRAY_FIELDS = ("data", "fft_data", "spectrogram_data", "polar_data")

#: Chunks gathered before they are packed into one compact block (~2 s at the live
#: 30 ms poll). Packing a block is one numpy conversion per array field.
HISTORY_BLOCK_CHUNKS = 64

_ACQ_NONE = 2      # raw flag bit: acquisition timestamp was None
_CONTINUOUS = 1    # raw flag bit: row was continuous


def _strict_equal(left: Any, right: Any) -> bool:
    """Equal as JSON and as Python types (``1 != 1.0 != True``, ``0.0 != -0.0``, key order)."""

    if left is right:
        return True
    kind = type(left)
    if kind is not type(right):
        return False
    if kind is float:
        return left == right and math.copysign(1.0, left) == math.copysign(1.0, right)
    if kind is dict:
        if len(left) != len(right):
            return False
        for (lkey, lvalue), (rkey, rvalue) in zip(left.items(), right.items()):
            if lkey != rkey or not _strict_equal(lvalue, rvalue):
                return False
        return True
    if kind is list or kind is tuple:
        return len(left) == len(right) and all(map(_strict_equal, left, right))
    return left == right


class _MetaCheck:
    """What must still be compared once a payload's metadata ``==`` the previous one.

    ``==`` is C-level but blind to types (``1 == 1.0 == True``), to the sign of a float
    zero, to key order and to the types inside nested containers. For the previous
    metadata this records its key order, its value types, its zero-valued floats and
    its non-empty container values, so a new chunk costs ``==`` plus two tuple compares plus a
    strict check of just those few values (``_strict_equal`` semantics)."""

    __slots__ = ("meta", "keys", "types", "careful")

    def __init__(self, meta: dict):
        self.meta = meta
        self.keys = tuple(meta)
        self.types = tuple(map(type, meta.values()))
        # an empty container that ``==`` another is strictly equal to it: skip those
        self.careful = tuple(
            key for key, value in meta.items()
            if (type(value) in (dict, list, tuple) and value)
            or (type(value) is float and value == 0.0)
        )

    def same(self, meta: dict) -> bool:
        last = self.meta
        if meta != last or tuple(meta) != self.keys or tuple(map(type, meta.values())) != self.types:
            return False
        return all(_strict_equal(meta[key], last[key]) for key in self.careful)


def _history_meta(payload: dict) -> dict:
    """The payload with its row fields and ``ts`` blanked and no phase snapshot.

    Key order is the payload's own; ``phase_cycle_diagnostic`` is set to None exactly as
    the replaced code did (``history_payload["phase_cycle_diagnostic"] = None``)."""

    meta = dict(payload)
    for name in HISTORY_ARRAY_FIELDS:
        if name in meta:
            meta[name] = None
    meta["ts"] = None
    meta["phase_cycle_diagnostic"] = None
    return meta


def _legacy_history_payload(payload: dict) -> dict:
    history_payload = dict(payload)
    history_payload["phase_cycle_diagnostic"] = None
    return history_payload


class _CompactBlock:
    """Up to ``HISTORY_BLOCK_CHUNKS`` payloads packed into a handful of arrays."""

    __slots__ = ("ts", "ts_lo", "ts_hi", "metas", "fields", "sample_count")

    def __init__(self, ts, metas, fields, sample_count):
        self.ts = ts                    # float64 (chunks,)
        finite = ts[np.isfinite(ts)]
        self.ts_lo = float(finite.min()) if finite.size == ts.size and ts.size else -math.inf
        self.ts_hi = float(finite.max()) if finite.size == ts.size and ts.size else math.inf
        self.metas = metas              # tuple of (mostly shared) metadata dicts
        self.fields = fields            # tuple of (name, float64 rows, int64 offsets)
        self.sample_count = sample_count

    def selected(self, start_ts: float, end_ts: float) -> list[int]:
        if self.ts_hi < start_ts or self.ts_lo > end_ts:
            return []
        mask = (self.ts >= start_ts) & (self.ts <= end_ts)
        return np.flatnonzero(mask).tolist()

    def materialize(self, indices: list[int]) -> list[dict]:
        ts_list = self.ts.tolist()
        converted: dict[int, tuple] = {}   # a shared array is converted once
        rows = []
        for name, values, offsets in self.fields:
            if id(values) not in converted:
                converted[id(values)] = (values.tolist(), offsets.tolist())
            rows.append((name, *converted[id(values)]))
        out = []
        for index in indices:
            chunk = dict(self.metas[index])
            for name, values, offsets in rows:
                chunk[name] = values[offsets[index]:offsets[index + 1]]
            chunk["ts"] = ts_list[index]
            out.append(chunk)
        return out


class _LooseBlock:
    """Fallback for payloads that do not have the dashboard's shape: kept as the old copies."""

    __slots__ = ("chunks", "sample_count")

    def __init__(self, chunks, sample_count):
        self.chunks = [_legacy_history_payload(chunk) for chunk in chunks]
        self.sample_count = sample_count

    def selected(self, start_ts: float, end_ts: float) -> list[int]:
        return [i for i, chunk in enumerate(self.chunks) if start_ts <= chunk["ts"] <= end_ts]

    def materialize(self, indices: list[int]) -> list[dict]:
        return [dict(self.chunks[i]) for i in indices]


def _chunk_samples(payload: dict) -> int:
    rows = payload.get("data")
    return max(1, len(rows)) if isinstance(rows, list) else 1


class HistorySnapshot:
    """The chunks one ``/api/stream/history`` request selected, materialised on demand.

    Taken on the event loop (cheap: block references and indices); ``materialize`` turns
    them into the payload dicts and may run on a worker thread -- packed blocks are never
    changed after packing, and appended payloads are never mutated after the append."""

    __slots__ = ("_parts",)

    def __init__(self, parts):
        self._parts = parts

    def materialize(self) -> list[dict]:
        out: list[dict] = []
        for chunks in self.blocks():
            out.extend(chunks)
        return out

    def blocks(self):
        """The selected payloads, one packed block (or the unpacked tail) at a time."""

        for block, indices in self._parts:
            if block is None:
                yield [_legacy_history_payload(payload) for payload in indices]
            else:
                yield block.materialize(indices)


#: One history response is built and encoded at a time (eeg-review F3): a long window
#: needs its JSON bytes in memory, and a second request waits -- on its worker thread,
#: never on the event loop -- instead of doubling that.
_HISTORY_ENCODE_LOCK = threading.Lock()


def _encode_pieces(snapshot: HistorySnapshot) -> bytes:
    """``{"chunks":[...]}`` encoded one block at a time.

    ``json.dumps`` holds the GIL for the whole of one call, so a single dump of a long
    window held the event loop for seconds (eeg-review F1). Dumping each block's list
    (a few hundred rows) separately and joining the pieces gives the same bytes --
    with these separators a list's JSON is its items' JSON joined by ``,`` -- while the
    interpreter can switch to the loop between pieces; each block's payload objects are
    dropped as soon as it is encoded, so only the bytes accumulate."""

    out = bytearray(b'{"chunks":[')
    first = True
    for chunks in snapshot.blocks():
        if not chunks:
            continue
        piece = json.dumps(chunks, ensure_ascii=False, allow_nan=False, indent=None,
                           separators=(",", ":"))
        del chunks
        if not first:
            out += b","
        out += piece[1:-1].encode("utf-8")
        first = False
        del piece
        time.sleep(0)   # offer the GIL to the event loop between pieces
    out += b"]}"
    # a view, not a copy: Starlette sends a memoryview body as is (eeg-review R3)
    return memoryview(out)


def encode_history_json(snapshot: HistorySnapshot) -> memoryview:
    """The exact bytes returning ``{"chunks": snapshot.materialize()}`` from the route
    sent, built piecewise. Run on a worker thread; requests are serialised."""

    with _HISTORY_ENCODE_LOCK:
        return _encode_pieces(snapshot)


_HISTORY_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None
_HISTORY_EXECUTOR_LOCK = threading.Lock()


def _history_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _HISTORY_EXECUTOR
    with _HISTORY_EXECUTOR_LOCK:
        if _HISTORY_EXECUTOR is None:
            _HISTORY_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="stream-history")
        return _HISTORY_EXECUTOR


async def serve_history_json(snapshot: HistorySnapshot) -> memoryview:
    """Build one history body on the history's own single worker thread (eeg-review
    R2): waiting requests queue there and hold no thread of the default pool."""

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_history_executor(), encode_history_json, snapshot)


class StreamHistoryStore:
    """Dashboard payload history, packed into numpy blocks, bounded by samples."""

    def __init__(self, max_samples: int, block_chunks: int = HISTORY_BLOCK_CHUNKS):
        self.max_samples = int(max_samples)
        self._block_chunks = max(1, int(block_chunks))
        self._blocks: collections.deque = collections.deque()
        self._pending: list[dict] = []
        self._pending_samples = 0
        self._block_samples = 0
        self._last_meta: _MetaCheck | None = None

    @property
    def sample_count(self) -> int:
        return self._block_samples + self._pending_samples

    def append(self, payload: dict) -> None:
        """Keep one broadcast payload (by reference until its block is packed)."""

        self._pending.append(payload)
        self._pending_samples += _chunk_samples(payload)
        if len(self._pending) >= self._block_chunks:
            self._pack()

    def clear(self) -> None:
        self._blocks.clear()
        self._pending = []
        self._pending_samples = 0
        self._block_samples = 0
        self._last_meta = None

    def snapshot(self, start_ts: float, end_ts: float) -> HistorySnapshot:
        parts = []
        for block in self._blocks:
            indices = block.selected(start_ts, end_ts)
            if indices:
                parts.append((block, indices))
        pending = [p for p in self._pending if start_ts <= p["ts"] <= end_ts]
        if pending:
            parts.append((None, pending))
        return HistorySnapshot(parts)

    def _pack(self) -> None:
        chunks, self._pending = self._pending, []
        samples, self._pending_samples = self._pending_samples, 0
        block = self._compact(chunks, samples)
        if block is None:
            block = _LooseBlock(chunks, samples)
        self._blocks.append(block)
        self._block_samples += samples
        while self._blocks and self.sample_count - self._blocks[0].sample_count >= self.max_samples:
            self._block_samples -= self._blocks.popleft().sample_count

    def _compact(self, chunks: list[dict], samples: int) -> _CompactBlock | None:
        names = tuple(name for name in HISTORY_ARRAY_FIELDS if name in chunks[0])
        absent = tuple(name for name in HISTORY_ARRAY_FIELDS if name not in names)
        stamps = [chunk.get("ts") for chunk in chunks]
        if set(map(type, stamps)) != {float}:
            return None
        if absent and any(name in chunk for chunk in chunks for name in absent):
            return None
        metas = []
        check = self._last_meta
        for chunk in chunks:
            meta = _history_meta(chunk)
            if check is not None and check.same(meta):
                meta = check.meta
            else:
                check = _MetaCheck(meta)
            metas.append(meta)
        fields: list[tuple] = []
        packed: list[_PackedField] = []
        for name in names:
            series = [chunk.get(name) for chunk in chunks]
            if set(map(type, series)) != {list}:
                return None
            field = next(
                # ``fft_data`` is the very same list object as ``data``: pack it once
                (done for done in packed if all(map(operator.is_, series, done.series))),
                None,
            )
            if field is None:
                field = _PackedField.pack(series, packed)
                if field is None:
                    return None
                packed.append(field)
            fields.append((name, field.values, field.offsets))
        self._last_meta = check
        ts = np.array(stamps, dtype=np.float64)
        ts.flags.writeable = False
        return _CompactBlock(ts, tuple(metas), tuple(fields), samples)


class _PackedField:
    """One row field of a block while it is being packed (not retained)."""

    __slots__ = ("series", "lengths", "flat", "values", "offsets", "_zeros")

    def __init__(self, series, lengths, flat, values, offsets):
        self.series, self.lengths, self.flat = series, lengths, flat
        self.values, self.offsets = values, offsets
        self._zeros = None

    def zeros(self):
        """Positions and signs of this field's exact zeros (computed once)."""

        if self._zeros is None:
            where = np.argwhere(self.values == 0.0).tolist() if self.values.size else []
            self._zeros = [(row, col, math.copysign(1.0, self.flat[row][col])) for row, col in where]
        return self._zeros

    @classmethod
    def pack(cls, series: list[list], packed: list["_PackedField"]):
        """A float64 (rows, channels) array plus chunk offsets, or None when the rows are
        not lists of one width. Rows are Python floats -- the dashboard builder's
        ``round(float(v), 2)`` (``build_dashboard_display_chunk``). When the values equal
        an already packed field (equal filter modes) and so do the bits -- ``==`` cannot
        tell ``0.0`` from ``-0.0`` -- that field's arrays are shared instead."""

        lengths = list(map(len, series))
        flat = list(chain.from_iterable(series))
        # every row a list and every value a Python float (eeg-review F5): anything
        # else -- an int, a bool, None (which fromiter would turn into NaN), a numpy
        # scalar -- keeps the block in the old form, so its JSON cannot change
        if flat and (set(map(type, flat)) != {list}
                     or not set(map(type, chain.from_iterable(flat))) <= {float}):
            return None
        for done in packed:
            if done.lengths == lengths and done.flat == flat and all(
                math.copysign(1.0, flat[row][col]) == sign for row, col, sign in done.zeros()
            ):
                return cls(series, lengths, flat, done.values, done.offsets)
        if not flat:
            values = np.empty((0,), dtype=np.float64)
        else:
            width = len(flat[0])
            if min(map(len, flat)) != width or max(map(len, flat)) != width:
                return None
            try:
                values = np.fromiter(chain.from_iterable(flat), dtype=np.float64,
                                     count=len(flat) * width).reshape(len(flat), width)
            except (TypeError, ValueError):
                return None
        offsets = np.zeros(len(series) + 1, dtype=np.int64)
        np.cumsum(lengths, out=offsets[1:])
        values.flags.writeable = False
        offsets.flags.writeable = False
        return cls(series, lengths, flat, values, offsets)


class _RawRecord:
    """A read-time view of one polled raw batch: timestamps, acquisition times and
    channels in one float64 array, coordinates, packet counters and flags in one int64
    array. The store itself keeps plain tuples, which the collector stops tracking
    (they hold only arrays, ints and strings), so a full store adds nothing to scan."""

    __slots__ = ("floats", "ints", "generation", "wireless", "authority", "sample_count")

    def __init__(self, floats, ints, generation, wireless, authority):
        self.floats = floats            # (n, 2 + channels): timestamp, acquisition time, channels
        self.ints = ints                # (n, 3): coordinate, packet counter (-1 = None), flags
        self.generation = generation
        self.wireless = wireless
        self.authority = authority
        self.sample_count = int(floats.shape[0])


class RawHistoryStore:
    """Raw pre-notch samples with continuity evidence, bounded by samples.

    Batches are gathered (by reference to their per-row lists, with a copy of the
    channel block) and packed ``RAW_BLOCK_CHUNKS`` at a time -- or sooner, when the
    stream generation, wireless/BrainFlow evidence or authority changes, or a reader
    asks -- into one float64 and one int64 array."""

    def __init__(self, max_samples: int = RAW_HISTORY_MAX_SAMPLES,
                 block_chunks: int = HISTORY_BLOCK_CHUNKS):
        self.max_samples = int(max_samples)
        self._block_chunks = max(1, int(block_chunks))
        self._records: collections.deque = collections.deque()
        self._samples = 0
        self._pending: list[tuple] = []
        self._pending_key: tuple | None = None
        self._break_next_row = False

    def mark_discontinuity(self) -> None:
        """Rows were lost (a batch could not be kept): the next kept row is recorded as
        discontinuous, so a capture or gap summary spanning the loss says so.

        Batches already gathered came BEFORE the loss, so they are packed first, with
        their own continuity (eeg-review R1): the mark lands on the first row kept
        after the loss, never on rows up to ~2 s before it."""

        self._flush()
        self._break_next_row = True

    @property
    def sample_count(self) -> int:
        return self._samples

    def clear(self) -> None:
        self._records.clear()
        self._pending = []
        self._pending_key = None
        self._break_next_row = False
        self._samples = 0

    def append(self, *, channels, timestamps, acquisition_times, coordinates, counters,
               continuity, generation: int, wireless: bool, authority: str) -> None:
        """Keep one batch. ``channels`` is (channels, n); the per-row lists are length n
        and are not changed by the caller afterwards; ``acquisition_times`` and
        ``counters`` may hold None."""

        key = (int(generation), bool(wireless), str(authority))
        if self._pending and key != self._pending_key:
            self._flush()
        self._pending_key = key
        self._pending.append((
            np.array(channels, dtype=np.float64),
            timestamps, acquisition_times, coordinates, counters, continuity,
        ))
        self._samples += len(timestamps)
        if len(self._pending) >= self._block_chunks:
            self._flush()

    def _flush(self) -> None:
        if not self._pending:
            return
        batches, self._pending = self._pending, []
        try:
            self._pack(batches)
        except Exception as exc:  # noqa: BLE001 -- fail closed: drop, log, mark the gap
            lost = sum(len(batch[1]) for batch in batches)
            self._samples -= lost
            self.mark_discontinuity()
            logger.error("raw history: %d gathered samples could not be packed and were "
                         "dropped; the next kept row is marked discontinuous: %r", lost, exc)

    def _pack(self, batches: list[tuple]) -> None:
        generation, wireless, authority = self._pending_key
        timestamps = list(chain.from_iterable(batch[1] for batch in batches))
        acquisition_times = list(chain.from_iterable(batch[2] for batch in batches))
        counters = list(chain.from_iterable(batch[4] for batch in batches))
        channel_rows = (
            batches[0][0] if len(batches) == 1
            else np.concatenate([batch[0] for batch in batches], axis=1)
        )
        n = len(timestamps)
        floats = np.empty((n, 2 + channel_rows.shape[0]), dtype=np.float64)
        floats[:, 0] = timestamps
        floats[:, 2:] = channel_rows.T
        ints = np.empty((n, 3), dtype=np.int64)
        ints[:, 0] = list(chain.from_iterable(batch[3] for batch in batches))
        flags = np.fromiter(chain.from_iterable(batch[5] for batch in batches),
                            dtype=np.int64, count=n)
        if None in acquisition_times or None in counters:
            acq_none = np.fromiter((value is None for value in acquisition_times), dtype=bool, count=n)
            floats[:, 1] = [math.nan if value is None else value for value in acquisition_times]
            ints[:, 1] = [-1 if value is None else value for value in counters]
            flags |= acq_none.astype(np.int64) * _ACQ_NONE
        else:
            floats[:, 1] = acquisition_times
            ints[:, 1] = counters
        if self._break_next_row:
            flags[0] &= ~_CONTINUOUS
            self._break_next_row = False
        ints[:, 2] = flags
        floats.flags.writeable = False
        ints.flags.writeable = False
        self._records.append((floats, ints, generation, wireless, authority))
        while self._records and self._samples - self._records[0][0].shape[0] >= self.max_samples:
            self._samples -= self._records.popleft()[0].shape[0]

    def select(self, start_s: float | None, end_s: float | None, *, half_open_capture: bool):
        """Yield ``(record, indices)`` for rows in the window.

        ``half_open_capture`` (``capture_raw_pre_notch_interval``): ``start <= t < end``,
        a NaN timestamp never selected. Otherwise (``raw_gap_summary``): a row is skipped
        only when ``t < start`` or ``t >= end`` -- the replaced loops' exact tests.
        Readers run on the event loop, like ``append``; gathered batches are packed first."""

        self._flush()
        for stored in self._records:
            stamps = stored[0][:, 0]
            if half_open_capture:
                mask = (stamps >= start_s) & (stamps < end_s)
            else:
                mask = np.ones(stamps.shape[0], dtype=bool)
                if start_s is not None:
                    mask &= ~(stamps < start_s)
                if end_s is not None:
                    mask &= ~(stamps >= end_s)
            indices = np.flatnonzero(mask)
            if indices.size:
                yield _RawRecord(*stored), indices


def raw_rows(record: _RawRecord, indices) -> dict:
    """The selected rows of one record as the Python values the replaced code returned."""

    floats = record.floats[indices]
    ints = record.ints[indices]
    flags = ints[:, 2].tolist()
    counters = ints[:, 1].tolist()
    acquisition = floats[:, 1].tolist()
    coordinates = ints[:, 0].tolist()
    prefix = "wireless-cycle:" if record.wireless else "brainflow-row:"
    return {
        "timestamps_s": floats[:, 0].tolist(),
        "channels_uv": floats[:, 2:].tolist(),
        "coordinates": coordinates,
        "counters": [None if value < 0 else value for value in counters],
        "acquisition_times": [
            None if flag & _ACQ_NONE else value for value, flag in zip(acquisition, flags)
        ],
        "identities": [f"{prefix}{value}" for value in coordinates],
        "continuity": [bool(flag & _CONTINUOUS) for flag in flags],
    }


__all__ = [
    "HISTORY_ARRAY_FIELDS",
    "HISTORY_BLOCK_CHUNKS",
    "HistorySnapshot",
    "RAW_HISTORY_MAX_SAMPLES",
    "RawHistoryStore",
    "StreamHistoryStore",
    "encode_history_json",
    "serve_history_json",
    "raw_rows",
]
