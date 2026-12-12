"""place the 10-second slices on the computer's clock from marker send times.

(operator, option 1C) "The 10-second slices are placed on the computer's clock.
All recorded Runs are re-extracted with each slice re-placed from the recorded send times of the
marker bytes, with no new recording, and the live-stream timestamps are corrected at the source
so future recordings follow the computer's clock."

Method (``CLOCK_LAG_INVESTIGATION.md``, section (a); ``CLOCK_LAG_SECOND_READ.md``)
-------------------------------------------------------------------------------
* WHEN is the host's monotonic clock: every marker byte's send time
  (``host_send_monotonic_time_s``) and CONDITION_START/END are on it.
* WHICH samples is the SD row ordinal. Every marker byte found on the card pairs with a recorded
  send time. The board's rate against the host clock is estimated over gap-free intervals; the
  host time of SD row ``r`` after marker attempt ``k`` is ``o_k + r / f`` with ``o_k`` the median
  per-byte offset of attempt ``k``. A hidden board pause (an offset step) is therefore absorbed
  locally, at each marker frame.
* A slice starts at ``ceil(f * (CONDITION_START - L - o_k))`` where ``k`` is the last attempt of
  the epoch's own onset frame and ``L`` the latency allowance (default 0 ms, a named value).
  The slice then spans exactly 2,500 rows, so a pause inside it is handled exactly as
  before: the slice spans 10 s plus the pause. No new pause rule exists here (leaves it open).
* The live slice uses the live stream's recorded marker observations: the lag of the live clock
  against the computer's clock at the onset frame is the median of (observation stamp - send time)
  over that frame's bytes; the slice starts at the first live row whose stamp is at or after
  ``CONDITION_START + lag - L``.

Nothing here changes the model, a threshold or an estimator.
"""

from __future__ import annotations

import bisect
import json
import math
from pathlib import Path

import numpy as np

from .contracts import DEFAULT_LATENCY_ALLOWANCE_MS, DEFAULT_PLACEMENT_BASIS, ExtractionError
from .slice_policy import (
    LIVE_OVERLAP_BASIS,
    RETAINED_LIVE_SAMPLES,
    RETAINED_SD_SAMPLES,
    SD_SLICE_OUTSIDE_STRETCH_ERROR,
    ended_overlap,
)

PLACEMENT_POLICY_ID = "d98_host_send_time_placement.v1"
PLACEMENT_BASIS_HOST = DEFAULT_PLACEMENT_BASIS
#: Explicit, recorded opt-out used only for fixtures and legacy comparison; never the default.
PLACEMENT_BASIS_LEGACY = "live_clock_legacy"
SEND_TIMES_MISSING_ERROR = "host_send_times_missing"
SEND_TIMES_UNMATCHED_ERROR = "host_send_times_unmatched"
C3A_FAILED_ERROR = "c3a_anchor_inconsistent"
C3_SIGN_ERROR = "c3_sign_violation"
LIVE_LAG_INCONSISTENT_ERROR = "live_lag_inconsistent"
#: One named error for an epoch that cannot be placed (extraction refuses and lists the epochs).
UNPLACEABLE_ERROR = "d98_slice_placement_unplaceable"
LEGACY_PLACEMENT_REFUSED_ERROR = "d98_legacy_placement_refused"

#: Allowances the comparison reports besides the configured one (the measured bound).
COMPARISON_LATENCY_ALLOWANCES_MS = (0.0, 25.0, 54.0)

#: A change of the per-attempt offset of at least this many seconds between consecutive attempts
#: is a hidden board pause (the investigation's step threshold).
PAUSE_STEP_S = 0.006
#: C3 tolerance: a placed slice start lies within this of CONDITION_START on the host clock.
#: Two SD row periods (8 ms): ceil rounding costs up to one period (4 ms); the median offset of
#: an attempt (34 bytes in a real frame, per-byte scatter SD 1.3-4.3 ms) adds under 1 ms. Hidden pauses
#: of 6-10 ms between the anchors are therefore inside the tolerance and larger ones are not.
C3_TOLERANCE_S = 0.008
#: Minimum paired bytes for an attempt to serve as an anchor.
MIN_PAIRED_BYTES = 5

ONSET_FRAME_TYPE = "CONDITION_ONSET"


def _jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtractionError("source_artifact_mismatch", f"Invalid JSONL artifact: {Path(path).name}") from exc


def load_send_attempts(semantic_path: Path) -> list[dict]:
    """Every transmitted frame attempt with its byte send times, in send order.

    Each item: ``frame_type``, ``sequence_index``, ``attempt`` number, ``sends`` and ``bytes``
    (aligned lists), ``first_send`` and ``last_send``.
    """

    attempts: list[dict] = []
    for event in _jsonl(semantic_path):
        for attempt in event.get("attempts") or []:
            writes = attempt.get("marker_writes") or []
            writes = [w for w in writes if w.get("host_send_monotonic_time_s") is not None]
            if not writes:
                continue
            attempts.append({
                "frame_type": event.get("frame_type"),
                "sequence_index": event.get("sequence_index"),
                "attempt": int(attempt.get("attempt_number", 0)),
                "sends": [float(w["host_send_monotonic_time_s"]) for w in writes],
                "bytes": [int(w["marker_byte"]) for w in writes],
            })
    attempts.sort(key=lambda item: item["sends"][0])
    for item in attempts:
        item["first_send"], item["last_send"] = item["sends"][0], item["sends"][-1]
    return attempts


def sd_markers_and_breaks(sd_path: Path, *, source_kind: str) -> tuple[list[tuple[int, int]], list[int]]:
    """``(row ordinal, marker byte)`` for every nonzero marker-mode AUX1 byte on the card, and the rows where the
    card's stretches begin (a stream stop/start or counter break: card rows no longer advance with host time)."""

    if source_kind == "physical_openbci_cyton_daisy":
        from eeg.acquisition.openbci_sd import inspect_openbci_cyton_daisy_sd, sd_unbroken_stretches

        inspection = inspect_openbci_cyton_daisy_sd(Path(sd_path))
        markers = [
            (int(row.frame_index), int(row.marker_byte)) for row in inspection.rows if row.marker_byte not in (None, 0)
        ]
        return markers, [int(stretch.first_row) for stretch in sd_unbroken_stretches(inspection)[1:]]
    from emulators.provisional_sd import parse_provisional_sd_file

    return [
        (int(row.frame_index), int(row.raw_aux_bytes[0]))
        for row in parse_provisional_sd_file(Path(sd_path))
        if row.raw_aux_bytes and int(row.raw_aux_bytes[0]) != 0
    ], []


def sd_marker_rows(sd_path: Path, *, source_kind: str) -> list[tuple[int, int]]:
    """The card's marker bytes only (see ``sd_markers_and_breaks``)."""

    return sd_markers_and_breaks(sd_path, source_kind=source_kind)[0]


#: Nominal board rate used only to predict where the next marker byte lands while pairing.
PAIRING_RATE_HZ = 250.4
#: A card row may lie at most this far (rows) beyond its prediction; a stop or pause only ever lowers a row.
PAIRING_FORWARD_SLACK_ROWS = 12
#: Candidate start positions tried for the next attempt right after the previous one (card markers).
PAIRING_NARROW_CANDIDATES = 8
#: Candidate start positions tried when the narrow search finds under 60 % of the attempt (a card stop, a lost frame).
PAIRING_WIDE_CANDIDATES = 200
#: Card markers beyond an attempt's own length that the alignment window may span.
PAIRING_WINDOW_EXTRA = 3
#: An attempt is taken as found on the card (or in the live observations) only when at least this share of its
#: bytes align in order; frames share header bytes, so a handful of coincidental matches is not a frame.
MIN_ALIGNED_SHARE = 0.5
#: A paired byte whose offset differs from its attempt's median by more than this is dropped (a pause inside
#: the frame, or a wrong partner). MIN_PAIRED_BYTES is applied after dropping.
BYTE_OUTLIER_S = 0.015
#: When more than this share of an attempt's aligned bytes is more than ``BYTE_OUTLIER_S`` from the median, the
#: frame is taken as split by a pause and the later bytes (nearest CONDITION_START) set its offset.
MAX_DROPPED_SHARE = 1.0 / 3.0
#: Live frame lag: the retained bytes' lags must lie within this of one another ("a few ms"; two live row periods).
LIVE_LAG_SPREAD_MAX_S = 0.016
#: The live clock cannot gain on the computer's clock faster than the board runs ahead of nominal (about 1.8 ms
#: per second): a frame's observations lie no later than its send times plus the last accepted lag, plus this
#: base margin, plus this growth per second since that lag. A tighter bound than the frame spacing (0.77 s) keeps
#: a frame with missing observations from borrowing its identical second attempt.
LIVE_LAG_WINDOW_BASE_S = 0.05
LIVE_LAG_GAIN_S_PER_S = 0.002
#: Live C3: the lag read again from the first attempt after CONDITION_START, less the board's expected gain, may
#: differ from the anchor frame's lag by at most this (1.5 live row periods). A drop is lost rows or a pause between
#: the frames (recorded, not corrected); a rise is impossible and refuses the epoch.
LIVE_BRACKET_TOLERANCE_S = 0.012


def placement_constants() -> dict:
    """Every constant that shapes the placement, for the extraction record."""

    return {
        "PAUSE_STEP_S": PAUSE_STEP_S, "C3_TOLERANCE_S": C3_TOLERANCE_S, "MIN_PAIRED_BYTES": MIN_PAIRED_BYTES,
        "PAIRING_RATE_HZ": PAIRING_RATE_HZ, "PAIRING_FORWARD_SLACK_ROWS": PAIRING_FORWARD_SLACK_ROWS,
        "PAIRING_NARROW_CANDIDATES": PAIRING_NARROW_CANDIDATES, "PAIRING_WIDE_CANDIDATES": PAIRING_WIDE_CANDIDATES,
        "PAIRING_WINDOW_EXTRA": PAIRING_WINDOW_EXTRA, "BYTE_OUTLIER_S": BYTE_OUTLIER_S,
        "MAX_DROPPED_SHARE": MAX_DROPPED_SHARE, "LIVE_LAG_SPREAD_MAX_S": LIVE_LAG_SPREAD_MAX_S,
        "MIN_ALIGNED_SHARE": MIN_ALIGNED_SHARE, "LIVE_LAG_WINDOW_BASE_S": LIVE_LAG_WINDOW_BASE_S, "LIVE_LAG_GAIN_S_PER_S": LIVE_LAG_GAIN_S_PER_S, "LIVE_BRACKET_TOLERANCE_S": LIVE_BRACKET_TOLERANCE_S, "RATE_INTERVAL_MIN_S": 5.0,
    }


def _lcs_pairs(sent: list[int], window: list[int]) -> list[tuple[int, int]]:
    """Order-preserving longest common subsequence of two byte lists, as ``(sent index, window index)``."""

    n, m = len(sent), len(window)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            table[i][j] = table[i + 1][j + 1] + 1 if sent[i] == window[j] else max(table[i + 1][j], table[i][j + 1])
    i = j = 0
    out: list[tuple[int, int]] = []
    while i < n and j < m:
        if sent[i] == window[j]:
            out.append((i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def align_attempts(attempts: list[dict], values: list[int], plausible, on_result=None, window_ok=None) -> dict[int, list[tuple[int, int]]]:
    """Align whole frame attempts, in send order, to an ordered byte sequence by content.

    ``values`` is the card (or live-observation) byte sequence. Each attempt is aligned as a unit
    (order-preserving longest common subsequence against a window just past the previous attempt),
    so byte values that repeat inside a frame cannot be paired to a neighbour's. ``plausible(attempt
    index, item index)`` rejects a candidate start that cannot be this attempt (position or lag out
    of line with the previous pairing). ``on_result(attempt index, aligned or None)`` lets the caller
    update that state; ``window_ok(attempt index, item index)`` cuts the window where an item can no longer belong
    to this attempt (a card row too far ahead of the attempt's own send times). Returns ``{attempt index: [(byte index, item index), ...]}``.
    """

    result: dict[int, list[tuple[int, int]]] = {}
    pointer = 0
    for index, attempt in enumerate(attempts):
        sent = attempt["bytes"]
        best: tuple[int, int, list[tuple[int, int]]] | None = None
        for span in (PAIRING_NARROW_CANDIDATES, PAIRING_WIDE_CANDIDATES):
            for start in range(pointer, min(pointer + span, len(values))):
                if not plausible(index, start):
                    continue
                stop = min(start + len(sent) + PAIRING_WINDOW_EXTRA, len(values))
                if window_ok is not None:
                    while stop > start and not window_ok(index, stop - 1):
                        stop -= 1
                pairs = _lcs_pairs(sent, values[start:stop])
                if best is None or len(pairs) > best[0]:
                    best = (len(pairs), start, pairs)
            if best is not None and best[0] >= math.ceil(0.6 * len(sent)):
                break
        if best is None or best[0] < max(MIN_PAIRED_BYTES, math.ceil(MIN_ALIGNED_SHARE * len(sent))):
            if best is not None and best[0] >= MIN_PAIRED_BYTES:
                # Too few bytes to place this attempt, but they are its leftovers: consume them so the next
                # (identical) attempt cannot be paired with them.
                pointer = best[1] + best[2][-1][1] + 1
            if on_result:
                on_result(index, None)
            continue
        _, start, pairs = best
        result[index] = [(i, start + j) for i, j in pairs]
        pointer = start + pairs[-1][1] + 1
        if on_result:
            on_result(index, result[index])
    return result


def _consistent_subset(offsets: list[float]) -> list[int]:
    """Indexes of the bytes within ``BYTE_OUTLIER_S`` of the attempt's median offset.

    A hidden pause inside the frame splits it into two offsets, and the bytes nearest CONDITION_START (the
    later ones) are the ones that place the slice. So: (1) when the dropped bytes are a trailing run of at
    least ``MIN_PAIRED_BYTES`` that agree with one another, that run is used (a pause in the last third of the
    frame); (2) otherwise, when more than ``MAX_DROPPED_SHARE`` of the bytes are dropped, the reference is re-taken
    as the median of the later half and that subset is used if it has ``MIN_PAIRED_BYTES`` bytes.
    """

    def around(centre: float, pool=None) -> list[int]:
        return [i for i in (range(len(offsets)) if pool is None else pool) if abs(offsets[i] - centre) <= BYTE_OUTLIER_S]

    keep = around(float(np.median(offsets)))
    dropped = [i for i in range(len(offsets)) if i not in set(keep)]
    if len(dropped) >= MIN_PAIRED_BYTES and dropped == list(range(len(offsets) - len(dropped), len(offsets))):
        trailing = around(float(np.median([offsets[i] for i in dropped])), dropped)
        if len(trailing) == len(dropped):
            return trailing
    if len(dropped) > MAX_DROPPED_SHARE * len(offsets):
        later = around(float(np.median(offsets[len(offsets) // 2:])))
        if len(later) >= MIN_PAIRED_BYTES:
            keep = later
    return keep


def match_attempts(attempts: list[dict], markers: list[tuple[int, int]], break_rows=()) -> list[dict]:
    """Pair host attempts with card rows: whole-attempt content alignment, then per-byte outlier drop.

    Returns one item per attempt that keeps at least ``MIN_PAIRED_BYTES`` bytes, with the kept ``rows``
    and ``sends`` and the counts ``n_sent``, ``n_aligned`` and ``n_dropped``.
    """

    ordered = sorted(markers)
    rows = [row for row, _ in ordered]
    values = [byte for _, byte in ordered]
    state: dict = {"row": None, "send": None}
    breaks = sorted(int(row) for row in break_rows)

    def crosses_break(item: int) -> bool:
        """A stretch break lies between the last pairing and this row: rows there do not follow host time."""
        return bisect.bisect_right(breaks, rows[item]) > bisect.bisect_right(breaks, state["row"])

    def plausible(index: int, item: int) -> bool:
        if state["row"] is None or crosses_break(item):
            return True
        gap = attempts[index]["sends"][0] - state["send"]
        return state["row"] < rows[item] <= state["row"] + gap * PAIRING_RATE_HZ + PAIRING_FORWARD_SLACK_ROWS

    def remember(index: int, aligned) -> None:
        if aligned:
            state["row"], state["send"] = rows[aligned[-1][1]], attempts[index]["sends"][aligned[-1][0]]

    def within(index: int, item: int) -> bool:
        if state["row"] is None or crosses_break(item):
            return True
        gap = attempts[index]["last_send"] - state["send"]
        return rows[item] <= state["row"] + gap * PAIRING_RATE_HZ + PAIRING_FORWARD_SLACK_ROWS

    alignment = align_attempts(attempts, values, plausible, remember, within)
    matched: list[dict] = []
    for index in sorted(alignment):
        attempt, aligned = attempts[index], alignment[index]
        offsets = [attempt["sends"][i] - rows[item] / PAIRING_RATE_HZ for i, item in aligned]
        keep = _consistent_subset(offsets)
        if len(keep) < MIN_PAIRED_BYTES:
            continue
        matched.append({
            "frame_type": attempt["frame_type"], "sequence_index": attempt["sequence_index"], "attempt": attempt["attempt"],
            "rows": [rows[aligned[i][1]] for i in keep], "sends": [attempt["sends"][aligned[i][0]] for i in keep],
            "first_send": attempt["first_send"], "last_send": attempt["last_send"],
            "n_sent": len(attempt["bytes"]), "n_aligned": len(aligned), "n_dropped": len(aligned) - len(keep),
        })
    return matched


def board_model(matched: list[dict], *, stretch: dict | None = None, attempts: list[dict] | None = None) -> dict:
    """Board rate ``f`` (rows per host second) and per-attempt offsets ``o_k``, both on the host clock."""

    atts = [a for a in matched if len(a["rows"]) >= MIN_PAIRED_BYTES]
    if stretch:
        first, end = int(stretch["first_row"]), int(stretch["end_row"])
        atts = [a for a in atts if first <= min(a["rows"]) and max(a["rows"]) < end]
    atts.sort(key=lambda a: a["first_send"])
    if len(atts) < 3:
        raise ExtractionError(
            SEND_TIMES_UNMATCHED_ERROR,
            f"Only {len(atts)} marker attempts pair with card rows inside the Run's unbroken stretch; the host-clock placement needs at least 3 (D-98)",
        )
    r0 = np.array([a["rows"][0] for a in atts], dtype=float)
    s0 = np.array([a["sends"][0] for a in atts], dtype=float)
    dr, ds = np.diff(r0), np.diff(s0)
    long = ds > 5.0
    if not long.any():
        raise ExtractionError(SEND_TIMES_UNMATCHED_ERROR, "No pair of marker attempts is more than 5 s apart; the board rate cannot be estimated (D-98)")
    rate = float(np.median(dr[long] / ds[long]))
    for _ in range(3):
        offsets = np.array([np.median(np.array(a["sends"]) - np.array(a["rows"]) / rate) for a in atts])
        ok = np.abs(np.diff(offsets)) < PAUSE_STEP_S
        rows_mid = np.array([np.median(a["rows"]) for a in atts], dtype=float)
        sends_mid = np.array([np.median(a["sends"]) for a in atts], dtype=float)
        den = float(np.diff(sends_mid)[ok].sum())
        if ok.any() and den > 0:
            rate = float(np.diff(rows_mid)[ok].sum() / den)
    offsets = np.array([np.median(np.array(a["sends"]) - np.array(a["rows"]) / rate) for a in atts])
    last_attempt: dict = {}
    for item in attempts or []:
        key = (item["frame_type"], item["sequence_index"])
        last_attempt[key] = max(last_attempt.get(key, 0), int(item["attempt"]))
    return {"rate_hz": rate, "attempts": atts, "offsets": offsets, "steps": np.diff(offsets), "last_attempt_number": last_attempt}


def _anchor_index(model: dict, boundary: dict, *, host_start: float) -> int | None:
    """The last attempt of the epoch's own onset frame fully sent before CONDITION_START."""

    best = None
    for index, attempt in enumerate(model["attempts"]):
        if attempt["frame_type"] == ONSET_FRAME_TYPE and attempt["sequence_index"] == boundary["sequence_index"] and attempt["last_send"] < host_start:
            if best is None or attempt["last_send"] > model["attempts"][best]["last_send"]:
                best = index
    return best


def host_start_time(boundary: dict) -> float:
    """CONDITION_START on the computer's monotonic clock (the recorded stamp, else the LSL stamp, same clock)."""

    value = boundary.get("start_host_monotonic_s")
    return float(value if value is not None else boundary["start_time"])


def place_sd_start(model: dict, boundary: dict, *, latency_s: float) -> dict | None:
    host_start = host_start_time(boundary)
    k = _anchor_index(model, boundary, host_start=host_start)
    if k is None:
        return None
    f = model["rate_hz"]
    offset = float(model["offsets"][k])
    mapped = f * (host_start - latency_s - offset)
    start = math.ceil(mapped - 1e-9)
    anchor = model["attempts"][k]
    sent_aligned = int(anchor.get("n_aligned", len(anchor["rows"])))
    dropped = int(anchor.get("n_dropped", 0))
    # Sanity only: an attempt with fewer than MIN_PAIRED_BYTES consistent bytes never enters the model, so this cannot
    # be False. What C3a actually refuses is a sign violation (below); the anchor's attempt number is recorded.
    c3a_ok = len(anchor["rows"]) >= MIN_PAIRED_BYTES
    last_number = (model.get("last_attempt_number") or {}).get((anchor["frame_type"], anchor["sequence_index"]))
    anchor_is_last = None if last_number is None else int(anchor["attempt"]) == int(last_number)
    # The row's host time as read from the onset frame's OTHER attempts (not used to place it), where there are any.
    others = [
        i for i, a in enumerate(model["attempts"])
        if i != k and a["frame_type"] == ONSET_FRAME_TYPE and a["sequence_index"] == boundary["sequence_index"] and a["last_send"] < host_start
    ]
    independent = [float(model["offsets"][i]) + start / f + latency_s - host_start for i in others]
    # C3b: the first attempt sent after CONDITION_START. A hidden pause between the onset frame and that
    # attempt shows as a disagreement; where inside that bracket it fell is not known (open).
    # Bracket: the next epoch's onset frame only (RUN_END can lie minutes later, on a re-anchored clock).
    later = [i for i, a in enumerate(model["attempts"]) if a["first_send"] > host_start and a["frame_type"] == ONSET_FRAME_TYPE]
    backward = None
    if later:
        nxt = min(later, key=lambda i: model["attempts"][i]["first_send"])
        backward = float(model["offsets"][nxt]) + start / f + latency_s - host_start
    step = float(model["steps"][k]) if k < len(model["steps"]) else 0.0
    # A board pause only adds host time: an earlier attempt cannot read later than the anchor (independent reading
    # positive beyond tolerance) and a later one cannot read earlier (backward reading negative beyond tolerance).
    sign_violation = any(e > C3_TOLERANCE_S for e in independent) or (backward is not None and backward < -C3_TOLERANCE_S)
    return {
        "anchor_attempt": int(anchor["attempt"]), "anchor_is_last_attempt": anchor_is_last, "c3_sign_violation": bool(sign_violation),
        "anchor_index": k, "offset_s": offset, "rate_hz": f, "mapped_start_float": mapped, "start": start,
        "anchor_bytes_kept": len(anchor["rows"]), "anchor_bytes_dropped": dropped, "c3a_anchor_ok": bool(c3a_ok),
        "c3a_independent_errors_s": independent, "c3b_backward_error_s": backward,
        "pause_in_bracket_ms": step * 1000.0 if abs(step) >= PAUSE_STEP_S else 0.0,
    }


def select_sd_host(
    row_count: int, boundary: dict, fit: dict, model: dict, *, latency_ms: float = DEFAULT_LATENCY_ALLOWANCE_MS,
    sample_count: int = RETAINED_SD_SAMPLES,
) -> dict:
    """The SD slice on the host clock: same return shape as ``select_sd`` plus a ``placement`` block."""

    policy = "ceil_start_fixed_length_host_send_times"
    empty = {"start": 0, "end": 0, "count": 0, "mapped_start_float": None, "mapped_end_float": None, "rounding_policy": policy, "last_sample_time": None, "past_ended": None, "overlap_ms": None}
    if boundary["boundary_status"] != "identified":
        return {**empty, "status": "boundary_unavailable", "issues": list(boundary["issues"])}
    latency_s = float(latency_ms) / 1000.0
    placed = place_sd_start(model, boundary, latency_s=latency_s)
    if placed is None:
        return {**empty, "status": "host_placement_unavailable", "issues": [SEND_TIMES_UNMATCHED_ERROR]}
    if not placed["c3a_anchor_ok"]:
        return {**empty, "status": "c3a_failed", "issues": [C3A_FAILED_ERROR], "placement": placed}
    if placed["c3_sign_violation"]:
        return {**empty, "status": "c3_sign_failed", "issues": [C3_SIGN_ERROR], "placement": placed}
    start = int(placed["start"])
    end = start + int(sample_count)
    f, offset = placed["rate_hz"], placed["offset_s"]
    mapped = {"mapped_start_float": placed["mapped_start_float"], "mapped_end_float": f * (float(boundary["end_time"]) - latency_s - offset), "rounding_policy": policy}
    if start < 0 or end > row_count:
        return {**empty, **mapped, "status": "selection_out_of_bounds", "issues": ["selection_out_of_bounds"]}
    stretch = fit.get("fit_stretch")
    if stretch and not (int(stretch["first_row"]) <= start and end <= int(stretch["end_row"])):
        return {
            **empty, **mapped, "status": "outside_fit_stretch", "issues": [SD_SLICE_OUTSIDE_STRETCH_ERROR],
            "attempted_bounds": [start, end],
            "fit_stretch_bounds": [int(stretch["first_row"]), int(stretch["end_row"])],
        }
    overlap = ended_overlap(offset + (end - 1) / f + latency_s, float(boundary["end_time"]))
    return {
        **mapped, "status": "selected", "start": start, "end": end, "count": end - start, "issues": [],
        "last_sample_time": overlap["last_sample_time"], "past_ended": overlap["past_ended"], "overlap_ms": overlap["overlap_ms"],
        "overlap_basis": "host send-time line from the onset frame (D-98)",
        "placement": placed,
    }


def _live_support_ok(lags: list[float], keep: list[int]) -> bool:
    """Enough bytes support a live frame lag: at least ``MIN_PAIRED_BYTES`` and half of the aligned bytes, or the
    trailing run of the frame after a pause (the later bytes are the ones nearest CONDITION_START)."""

    if len(keep) < MIN_PAIRED_BYTES:
        return False
    trailing = keep == list(range(len(lags) - len(keep), len(lags)))
    return trailing or len(keep) >= MIN_ALIGNED_SHARE * len(lags)


def live_lag_table(attempts: list[dict], observations_path: Path) -> dict[tuple[str, int, int], dict]:
    """Lag of the live clock against the computer's clock per frame attempt, paired by content.

    The observation file's ``command_ordinal`` is a running count over the whole recording session
    (it starts at 6,678 or more in most Runs), so it is not used. Each attempt's bytes are aligned to the
    Run's observed byte sequence by content, in order (as the card pairing is). The lag of a byte is its
    observation stamp minus its send time; bytes more than ``BYTE_OUTLIER_S`` from the attempt's median
    are dropped, and the attempt is refused unless at least ``MIN_PAIRED_BYTES`` and half of its aligned bytes remain, all within
    ``LIVE_LAG_SPREAD_MAX_S`` of one another. No continuity with earlier lags is assumed (a live-stream
    restart re-anchors the clock by seconds). Keyed ``(frame_type, sequence_index, attempt)``; each value holds ``lag_s``, ``n``,
    ``n_dropped`` and ``spread_s`` for accepted attempts.
    """

    observed = [
        (int(row["marker_byte"]), float(row["host_observation_timestamp_s"]))
        for row in _jsonl(observations_path)
        if row.get("host_observation_timestamp_s") is not None and not row.get("dropped") and not row.get("missing")
    ]
    values = [byte for byte, _ in observed]
    stamps = [stamp for _, stamp in observed]
    state: dict = {"lag": None, "send": None}

    def within(index: int, item: int) -> bool:
        # The live clock gains on the computer's clock no faster than the board runs ahead of nominal and is
        # re-anchored down at a restart, so no byte of this attempt is observed later than the last accepted lag plus a
        # small margin growing with time. A frame missing observations therefore cannot borrow its identical
        # second attempt (0.77 s later) or the next frame.
        if state["lag"] is None:
            return True
        elapsed = max(0.0, attempts[index]["first_send"] - state["send"])
        return stamps[item] <= attempts[index]["last_send"] + state["lag"] + LIVE_LAG_WINDOW_BASE_S + LIVE_LAG_GAIN_S_PER_S * elapsed

    def remember(index: int, aligned) -> None:
        if not aligned:
            return
        lags = [stamps[item] - attempts[index]["sends"][i] for i, item in aligned]
        keep = _consistent_subset(lags)
        kept = [lags[i] for i in keep]
        if _live_support_ok(lags, keep) and max(kept) - min(kept) <= LIVE_LAG_SPREAD_MAX_S:
            state["lag"], state["send"] = float(np.median(kept)), attempts[index]["first_send"]

    alignment = align_attempts(attempts, values, lambda index, item: True, remember, within)
    table: dict[tuple[str, int, int], dict] = {}
    for index, aligned in alignment.items():
        attempt = attempts[index]
        lags = [stamps[item] - attempt["sends"][i] for i, item in aligned]
        keep = _consistent_subset(lags)
        kept = [lags[i] for i in keep]
        if not _live_support_ok(lags, keep) or max(kept) - min(kept) > LIVE_LAG_SPREAD_MAX_S:
            continue
        key = (str(attempt["frame_type"]), int(attempt["sequence_index"]) if attempt["sequence_index"] is not None else -1, int(attempt["attempt"]))
        table[key] = {"lag_s": float(np.median(kept)), "n": len(kept), "n_dropped": len(lags) - len(kept), "spread_s": float(max(kept) - min(kept))}
    return table


def live_lags(attempts: list[dict], observations_path: Path) -> dict[tuple[str, int, int], float]:
    """``live_lag_table`` reduced to ``{key: lag in seconds}`` for the accepted attempts."""

    return {key: value["lag_s"] for key, value in live_lag_table(attempts, observations_path).items()}


def select_live_host(
    rows, boundary: dict, lags: dict, board_rate_hz: float, *, latency_ms: float = DEFAULT_LATENCY_ALLOWANCE_MS,
    attempts: list[dict], sample_count: int = RETAINED_LIVE_SAMPLES,
) -> dict:
    """The live slice on the host clock: first live row stamped at/after CONDITION_START + lag - L."""

    empty = {"start": 0, "end": 0, "count": 0, "last_sample_time": None, "past_ended": None, "overlap_ms": None}
    if boundary["boundary_status"] != "identified":
        return {**empty, "status": "boundary_unavailable", "issues": list(boundary["issues"])}
    if not rows.monotonic:
        return {**empty, "status": "timestamp_nonmonotonic", "issues": ["decreasing_live_timestamps"]}
    host_start = host_start_time(boundary)
    sequence = boundary["sequence_index"]
    candidates = [
        a for a in attempts
        if a["frame_type"] == ONSET_FRAME_TYPE and a["sequence_index"] == sequence and a["last_send"] < host_start
        and (str(a["frame_type"]), int(sequence), int(a["attempt"])) in lags
    ]
    if not candidates:
        return {**empty, "status": "host_placement_unavailable", "issues": [SEND_TIMES_UNMATCHED_ERROR]}
    anchor = max(candidates, key=lambda a: a["last_send"])
    lag = lags[(str(anchor["frame_type"]), int(sequence), int(anchor["attempt"]))]
    last_number = max(int(a["attempt"]) for a in attempts if a["frame_type"] == ONSET_FRAME_TYPE and a["sequence_index"] == sequence)
    gain = float(board_rate_hz) / 250.0 - 1.0  # the live chain advances 8 ms per row; the board makes rate/2 rows a second
    # The frame's other attempt must give the same lag: it can only be lower later (rows lost), never higher.
    sibling_difference_ms = None
    for other in candidates:
        if other is not anchor:
            earlier = lags[(str(other["frame_type"]), int(sequence), int(other["attempt"]))]
            expected = earlier + gain * (anchor["first_send"] - other["first_send"])
            sibling_difference_ms = (lag - expected) * 1000.0
            if lag - expected > LIVE_BRACKET_TOLERANCE_S:
                return {**empty, "status": LIVE_LAG_INCONSISTENT_ERROR, "issues": [LIVE_LAG_INCONSISTENT_ERROR],
                        "placement": {"lag_s": lag, "anchor_attempt": int(anchor["attempt"]), "sibling_difference_ms": sibling_difference_ms}}
    # C3 for the live slice: the lag read again from the first attempt sent after CONDITION_START, less the board's expected gain.
    later = [a for a in attempts if a["first_send"] > host_start and a["frame_type"] == ONSET_FRAME_TYPE and (str(a["frame_type"]), int(a["sequence_index"]) if a["sequence_index"] is not None else -1, int(a["attempt"])) in lags]
    after = min(later, key=lambda a: a["first_send"]) if later else None
    bracket_deviation_ms = None
    if after is not None:
        after_lag = lags[(str(after["frame_type"]), int(after["sequence_index"]) if after["sequence_index"] is not None else -1, int(after["attempt"]))]
        bracket_deviation_ms = (after_lag - (lag + gain * (after["first_send"] - anchor["first_send"]))) * 1000.0
        if bracket_deviation_ms > LIVE_BRACKET_TOLERANCE_S * 1000.0:
            return {**empty, "status": C3_SIGN_ERROR, "issues": [C3_SIGN_ERROR],
                    "placement": {"lag_s": lag, "anchor_attempt": int(anchor["attempt"]), "bracket_deviation_ms": bracket_deviation_ms}}
    latency_s = float(latency_ms) / 1000.0
    threshold = host_start + lag - latency_s
    start = int(np.searchsorted(rows.timestamps, threshold, side="left"))
    end = start + int(sample_count)
    if end > len(rows.timestamps):
        return {**empty, "status": "selection_out_of_bounds", "issues": ["live_selection_out_of_bounds"]}
    # Host time of the last live row: the live chain advances 8 ms per row, the board by 2 / f.
    first_true = float(rows.timestamps[start]) - lag + latency_s
    last_true = first_true + (end - 1 - start) * 2.0 / float(board_rate_hz)
    overlap = ended_overlap(last_true, float(boundary["end_time"]))
    return {
        "status": "selected", "start": start, "end": end, "count": end - start, "issues": [],
        "last_sample_time": overlap["last_sample_time"], "past_ended": overlap["past_ended"], "overlap_ms": overlap["overlap_ms"],
        "overlap_basis": LIVE_OVERLAP_BASIS + "; corrected to the computer's clock at the onset frame (D-98)",
        "placement": {
            "lag_s": lag, "first_row_host_time_s": first_true, "start": start, "threshold": threshold,
            "anchor_attempt": int(anchor["attempt"]), "anchor_is_last_attempt": int(anchor["attempt"]) == last_number,
            "sibling_difference_ms": sibling_difference_ms, "bracket_deviation_ms": bracket_deviation_ms,
            # A drop beyond the tolerance is rows lost (8 ms each) or a pause between the onset frame and the next
            # frame, wherever it fell: recorded, not corrected (the hidden-pause rule is open).
            "rows_lost_or_pause_in_bracket": bracket_deviation_ms is not None and bracket_deviation_ms < -LIVE_BRACKET_TOLERANCE_S * 1000.0,
        },
    }


def placement_sensitivity(
    boundaries: list[dict], fit: dict, model: dict, live_rows, lags: dict, attempts: list[dict], *,
    row_count: int, allowances_ms: tuple[float, ...] = COMPARISON_LATENCY_ALLOWANCES_MS,
) -> list[dict]:
    """Per epoch, the SD and live start rows at each latency allowance (the comparison; no default changes)."""

    table = []
    for boundary in boundaries:
        entry = {"sequence_index": boundary["sequence_index"], "sd_start_by_allowance_ms": {}, "live_start_by_allowance_ms": {}}
        for allowance in allowances_ms:
            sd = select_sd_host(row_count, boundary, fit, model, latency_ms=allowance)
            live = select_live_host(live_rows, boundary, lags, model["rate_hz"], latency_ms=allowance, attempts=attempts)
            entry["sd_start_by_allowance_ms"][f"{allowance:g}"] = sd["start"] if sd["status"] == "selected" else None
            entry["live_start_by_allowance_ms"][f"{allowance:g}"] = live["start"] if live["status"] == "selected" else None
        table.append(entry)
    return table


def c3_report(sd_selections: list[dict], boundaries: list[dict]) -> dict:
    """C3 for the SD slices, against the computer's clock. Reports; the extraction refuses only a sign violation.

    * **C3a**: ``anchor_ok`` is a sanity flag that cannot be False (an attempt with fewer than ``MIN_PAIRED_BYTES``
      consistent bytes never enters the model); the anchor's attempt number is recorded. An independent reading that is
      positive beyond tolerance refuses the epoch (``c3_sign_failed``). Also recorded, not failing: ``independent_error_ms``, the placed
      row's host time minus CONDITION_START read from the onset frame's other attempts (not used to place
      the slice) where the frame has any; ``attempts_disagree`` when it exceeds ``C3_TOLERANCE_S``. A pause
      between the frame's two attempts does not move the placement (the later attempt is the anchor), so it
      is not a failure.
    * **C3b** (record only) ``c3b_error_ms``, the same quantity read from the first attempt sent after
      CONDITION_START. Beyond the tolerance means a hidden pause lies between the onset frame and that
      attempt; the slice start is then uncertain by the pause (the pause rule is open).
    """

    rows = []
    for boundary, selection in zip(boundaries, sd_selections, strict=True):
        placed = selection.get("placement") or {}
        independent = placed.get("c3a_independent_errors_s") or []
        backward = placed.get("c3b_backward_error_s")
        worst_ind = max((abs(e) for e in independent), default=None)
        rows.append({
            "sequence_index": boundary["sequence_index"],
            "c3a_anchor_ok": placed.get("c3a_anchor_ok", False),
            "independent_error_ms": None if worst_ind is None else worst_ind * 1000.0,
            "attempts_disagree": worst_ind is not None and worst_ind > C3_TOLERANCE_S,
            "c3b_error_ms": None if backward is None else backward * 1000.0,
            "pause_in_bracket": backward is not None and abs(backward) > C3_TOLERANCE_S,
            "pause_step_ms": placed.get("pause_in_bracket_ms"),
        })
    return {
        "tolerance_ms": C3_TOLERANCE_S * 1000.0,
        "epochs": rows,
        "c3a_failures": [r["sequence_index"] for r in rows if not r["c3a_anchor_ok"]],
        "c3a_attempts_disagree": [r["sequence_index"] for r in rows if r["attempts_disagree"]],
        "c3b_epochs_with_pause_in_bracket": [r["sequence_index"] for r in rows if r["pause_in_bracket"]],
        # The last epoch of a Run has no next onset frame: no C3b reading and no sign check (not "none found").
        "no_bracket": [r["sequence_index"] for r in rows if r["c3b_error_ms"] is None and r["c3a_anchor_ok"]],
    }


def c3_live_report(live_selections: list[dict], boundaries: list[dict]) -> dict:
    """C3 for the live slices (record only; a lag that rises, or two attempts that disagree upward, refuse the epoch).

    Per epoch: the anchor attempt, the lag, the deviation of the lag read again from the first attempt after
    CONDITION_START (negative: live rows were lost or the board paused somewhere between the two frames), and
    whether the anchor is not the frame's last attempt. The live slice is NOT corrected for such losses.
    """

    rows = []
    for boundary, selection in zip(boundaries, live_selections, strict=True):
        placed = selection.get("placement") or {}
        rows.append({
            "sequence_index": boundary["sequence_index"], "lag_s": placed.get("lag_s"), "anchor_attempt": placed.get("anchor_attempt"),
            "anchor_is_last_attempt": placed.get("anchor_is_last_attempt"), "sibling_difference_ms": placed.get("sibling_difference_ms"),
            "bracket_deviation_ms": placed.get("bracket_deviation_ms"),
            "rows_lost_or_pause_in_bracket": bool(placed.get("rows_lost_or_pause_in_bracket")),
        })
    return {
        "tolerance_ms": LIVE_BRACKET_TOLERANCE_S * 1000.0,
        "epochs": rows,
        "rows_lost_or_pause_in_bracket": [r["sequence_index"] for r in rows if r["rows_lost_or_pause_in_bracket"]],
        "anchor_not_last_attempt": [r["sequence_index"] for r in rows if r["anchor_is_last_attempt"] is False],
        # Epochs with no next onset frame (the last of the Run): no live C3 reading and no sign check.
        "no_bracket": [r["sequence_index"] for r in rows if r["lag_s"] is not None and r["bracket_deviation_ms"] is None],
        # The live counterpart of ``c3a_attempts_disagree``: the frame's two attempts give lags more than the tolerance apart.
        "attempts_disagree": [
            r["sequence_index"] for r in rows
            if r["sibling_difference_ms"] is not None and abs(r["sibling_difference_ms"]) > LIVE_BRACKET_TOLERANCE_S * 1000.0
        ],
    }


def guard_consequence(c3: dict, c3_live: dict, guard_spares: list[tuple[dict, dict]]) -> dict:
    """What the recorded losses do to the guard spare, per epoch. RECORD ONLY: no slice, start or guard changes.

    ``guard_spares`` holds ``(live, sd)`` dicts with ``guard_spare_ms`` per epoch, in epoch order. The SD spare is
    reduced by the board pause between the onset frame and the next onset (C3b; an upper bound, since the pause may
    fall after the slice). The live spare is reduced by the whole lag drop between the frames (``bracket_deviation``;
    board pause plus live-only row loss; also an upper bound). ``live_only_row_loss`` is the part of that drop the
    board pause does not explain (the board kept sampling: radio rows lost), beyond the live tolerance.
    """

    rows = []
    for c3_row, live_row, (live_spare, sd_spare) in zip(c3["epochs"], c3_live["epochs"], guard_spares, strict=True):
        pause_ms = max(0.0, c3_row["c3b_error_ms"] or 0.0) if c3_row.get("pause_in_bracket") else 0.0
        dev = live_row.get("bracket_deviation_ms")
        live_loss_ms = max(0.0, -dev) if live_row.get("rows_lost_or_pause_in_bracket") else 0.0
        live_only_ms = max(0.0, live_loss_ms - pause_ms)
        sd_spare_ms, live_spare_ms = sd_spare.get("guard_spare_ms"), live_spare.get("guard_spare_ms")
        rows.append({
            "sequence_index": c3_row["sequence_index"], "bracket_pause_ms": pause_ms, "live_bracket_loss_ms": live_loss_ms,
            "live_only_row_loss_ms": live_only_ms if live_only_ms > LIVE_BRACKET_TOLERANCE_S * 1000.0 else 0.0,
            "sd_guard_spare_ms": sd_spare_ms, "sd_adjusted_guard_spare_ms": None if sd_spare_ms is None else sd_spare_ms - pause_ms,
            "live_guard_spare_ms": live_spare_ms, "live_adjusted_guard_spare_ms": None if live_spare_ms is None else live_spare_ms - live_loss_ms,
        })
    return {
        "epochs": rows,
        "sd_guard_spare_negative_after_loss": [r["sequence_index"] for r in rows if r["sd_adjusted_guard_spare_ms"] is not None and r["sd_adjusted_guard_spare_ms"] < 0],
        "live_guard_spare_negative_after_loss": [r["sequence_index"] for r in rows if r["live_adjusted_guard_spare_ms"] is not None and r["live_adjusted_guard_spare_ms"] < 0],
        "live_only_row_loss_epochs": [r["sequence_index"] for r in rows if r["live_only_row_loss_ms"] > 0.0],
    }


def unplaceable_epochs(sd_selections: list[dict], live_selections: list[dict], boundaries: list[dict]) -> list[dict]:
    """Epochs whose SD or live slice could not be placed on the computer's clock, with the reason."""

    out = []
    for boundary, sd, live in zip(boundaries, sd_selections, live_selections, strict=True):
        reasons = []
        if sd["status"] in {"host_placement_unavailable", "c3a_failed", "c3_sign_failed"}:
            reasons.append(f"sd: {sd['status']}")
        if live["status"] == "host_placement_unavailable":
            reasons.append("live: no usable lag at the onset frame")
        if live["status"] in {C3_SIGN_ERROR, LIVE_LAG_INCONSISTENT_ERROR}:
            reasons.append(f"live: {live['status']} (the lag rose or the frame's two attempts disagree upward)")
        if reasons:
            out.append({"sequence_index": boundary["sequence_index"], "reasons": reasons})
    return out
