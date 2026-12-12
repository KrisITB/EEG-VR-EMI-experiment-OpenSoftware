"""Record-only wireless packet-skip counter (ledger T-432).

On the real Cyton+Daisy the live (radio) rows carry no packet counter and the
host regenerates their timestamps on an exact 8 ms grid, so a lost radio packet
leaves no trace in the live stream itself. After the Run the card file shows
it: the board writes every 250 Hz sample to the card and sends one 125 Hz live
row per two card rows, the live Cyton channels being the average of the two
(C integer division, truncating toward zero)::

    live[j] == trunc((card[2j] + card[2j + 1]) / 2)    on CH1..CH8, in ADC counts

(the Daisy channels use a (k-1, k) offset and are not used). This module pairs
each live row with the card by exact content on all eight Cyton channels. The
card position normally advances two lines per live row; a step above two is a
skip of ``(step - 2) / 2`` lost live rows (8 ms each). Corrupt card rows
(D-96) simply fail to match; matching resumes at the next live row whose pair is
intact, and any skip hidden inside the corrupt stretch shows as an extra-large
step there.

RECORD ONLY. Nothing here is a QC gate, exclusion, limit, acceptance rule or
analysis input; no epoch or live window changes. The record is written beside
the Run's other derived records (``derived/wireless_discontinuities.v1.json``),
never into ``raw/``: every file under ``raw/`` is hashed into the Run's raw
inventory at Run stop, and rewriting one would fail ``verify_raw_inventory``.
A Run with no card file, or one the live stream cannot be aligned to, is
``not_evaluated`` with its reason, never zero.
"""

from __future__ import annotations

import csv
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

import numpy as np

from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.wireless_discontinuities import (
    WIRELESS_DISCONTINUITIES_RELATIVE,
    WIRELESS_DISCONTINUITIES_SCHEMA,
    not_evaluated,
    read_wireless_discontinuities,
    wireless_skip_line,
)

from .io import atomic_write_json
from .openbci_sd import (
    OPENBCI_ADS1299_CANDIDATE_GAINS,
    OPENBCI_ADS1299_SCALE_UV,
    inspect_openbci_cyton_daisy_sd,
    trunc_half_counts,
)

logger = logging.getLogger("eeg-vr-emi")

MATCH_METHOD: Final[str] = "sd_pair_average_exact_match.v1"
CYTON_CHANNELS: Final[tuple[str, ...]] = tuple(f"CH{i}" for i in range(1, 9))
#: Candidate ADS1299 gains the live µV scale is tested against (evidence, not assumption).
#: Defined once in ``openbci_sd``; this name is kept for existing callers.
CANDIDATE_GAINS: Final[tuple[int, ...]] = OPENBCI_ADS1299_CANDIDATE_GAINS
#: The longest skip searched for. The stream watchdog already reports a stall of 2 s or more.
DEFAULT_MAX_SKIP_ROWS: Final[int] = 250
DEFAULT_ANCHOR_ROWS: Final[int] = 8
_ANCHOR_SEARCH_ROWS: Final[int] = 20_000
_FULL_SCALE_V: Final[float] = 4.5
_COUNTS_FULL_SCALE: Final[int] = (2**23) - 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: C integer ``/ 2`` (truncation toward zero); defined once in ``openbci_sd``.
_trunc_half = trunc_half_counts


_not_evaluated = not_evaluated


def match_wireless_to_sd(
    wireless_counts: np.ndarray,
    sd_counts: np.ndarray,
    *,
    timestamps: np.ndarray | None = None,
    sd_line_numbers: np.ndarray | None = None,
    max_skip_rows: int = DEFAULT_MAX_SKIP_ROWS,
    anchor_rows: int = DEFAULT_ANCHOR_ROWS,
) -> dict:
    """Pair live rows (n x 8 counts) with card rows (m x 8 counts); list the skips."""

    live = np.asarray(wireless_counts, dtype=np.int64)
    card = np.asarray(sd_counts, dtype=np.int64)
    n, m = len(live), len(card)
    if n == 0:
        return _not_evaluated("no live rows")
    if m < 2:
        return _not_evaluated("card file has fewer than two rows")
    pair = _trunc_half(card[:-1] + card[1:]).astype("<i8")
    live_keys = [row.tobytes() for row in live.astype("<i8")]
    index: dict[bytes, list[int]] = {}
    for position, row in enumerate(pair):
        index.setdefault(row.tobytes(), []).append(position)

    def matches(j: int, p: int) -> bool:
        return 0 <= p < len(pair) and j < n and live_keys[j] == pair[p].tobytes()

    anchor = None
    for j0 in range(min(n, _ANCHOR_SEARCH_ROWS)):
        if len(np.unique(live[j0])) == 1:
            continue  # flat rows (zeros, rails) pair with too many card positions
        for p0 in index.get(live_keys[j0], ()):
            span = min(anchor_rows, n - j0)
            if all(matches(j0 + i, p0 + 2 * i) for i in range(span)):
                anchor = (j0, p0)
                break
        if anchor is not None:
            break
    if anchor is None:
        return _not_evaluated(
            f"unaligned: no {anchor_rows}-row run of the live stream matches the card "
            f"(searched the first {min(n, _ANCHOR_SEARCH_ROWS)} live rows)",
            wireless_row_count=n,
            sd_row_count=m,
        )

    j_last, p_last = anchor
    events: list[dict] = []
    negative_steps: list[dict] = []
    matched = 1
    unmatched_after_anchor = 0
    for j in range(anchor[0] + 1, n):
        candidates = index.get(live_keys[j])
        if not candidates:
            unmatched_after_anchor += 1
            continue
        expected = p_last + 2 * (j - j_last)
        upper = expected + 2 * max_skip_rows
        best = None
        for p in candidates:
            if p <= p_last or p > upper:
                continue
            if best is None or abs(p - expected) < abs(best - expected):
                best = p
        if best is None:
            unmatched_after_anchor += 1
            continue
        if best > expected and j + 1 < n:
            # A jump must be confirmed by the next live row landing just after it,
            # so a coincidental content match never invents a skip.
            if not any(matches(j + 1, best + 2 * k) for k in range(1, max_skip_rows + 2)):
                unmatched_after_anchor += 1
                continue
        excess = best - expected
        if excess > 0:
            events.append({
                "wireless_row_index": int(j),
                "previous_matched_wireless_row_index": int(j_last),
                "unmatched_rows_before": int(j - j_last - 1),
                "sd_lines_advanced": int(2 + excess),
                "sd_lines_skipped": int(excess),
                "lost_rows": int(excess // 2),
                "odd_phase": bool(excess % 2),
                "timestamp": None if timestamps is None else float(timestamps[j]),
                "sd_row_index": int(best),
                "sd_source_line_number": None if sd_line_numbers is None else int(sd_line_numbers[best]),
            })
        elif excess < 0:
            negative_steps.append({
                "wireless_row_index": int(j),
                "sd_lines_short": int(-excess),
                "sd_source_line_number": None if sd_line_numbers is None else int(sd_line_numbers[best]),
            })
        matched += 1
        j_last, p_last = j, best
    return {
        "status": "evaluated",
        "reason": None,
        "wireless_row_count": int(n),
        "sd_row_count": int(m),
        "anchor": {
            "wireless_row_index": int(anchor[0]),
            "sd_row_index": int(anchor[1]),
            "sd_source_line_number": None if sd_line_numbers is None else int(sd_line_numbers[anchor[1]]),
        },
        "last_matched": {"wireless_row_index": int(j_last), "sd_row_index": int(p_last)},
        "matched_row_count": int(matched),
        # Live rows between the anchor and the last match that pair with no card
        # position (corrupt card rows, D-96). A skip inside such a stretch is still
        # counted, as the extra step at the next match.
        "unmatched_row_count": int(unmatched_after_anchor - (n - 1 - j_last)),
        # Live rows before the anchor / after the last match: not evaluated (a skip
        # there cannot be seen), listed so they are never read as clean.
        "rows_before_anchor": int(anchor[0]),
        "rows_after_last_match": int(n - 1 - j_last),
        "event_count": len(events),
        "lost_row_count": int(sum(item["lost_rows"] for item in events)),
        "skipped_sd_line_count": int(sum(item["sd_lines_skipped"] for item in events)),
        "negative_step_count": len(negative_steps),
        "negative_steps": negative_steps,
        "events": events,
    }


def _read_live(path: Path) -> tuple[np.ndarray, np.ndarray]:
    timestamps: list[float] = []
    values: list[list[float]] = []
    with path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or header[:9] != ["lsl_timestamp", *CYTON_CHANNELS]:
            raise ValueError("live recording does not have the lsl_timestamp,CH1..CH16 header")
        for row in reader:
            timestamps.append(float(row[0]))
            values.append([float(value) for value in row[1:9]])
    return np.asarray(timestamps, dtype=np.float64), np.asarray(values, dtype=np.float64).reshape(-1, 8)


def _counts_for_gain(live_uv: np.ndarray, gain: int) -> tuple[np.ndarray, bool]:
    scale = _FULL_SCALE_V / gain / _COUNTS_FULL_SCALE * 1_000_000.0
    raw = live_uv / scale
    counts = np.rint(raw)
    sample = slice(0, min(len(raw), 2000))
    integral = bool(np.all(np.abs(raw[sample] - counts[sample]) < 1e-3))
    return counts.astype(np.int64), integral


def evaluate_wireless_discontinuities(attempt_dir: str | Path, *, gain: int | None = None) -> dict:
    """Compute (never write) the skip record for one Run attempt directory."""

    attempt = Path(attempt_dir)
    base = {
        "schema_version": WIRELESS_DISCONTINUITIES_SCHEMA,
        "record_only": True,
        "method": MATCH_METHOD,
        "channels_matched": list(CYTON_CHANNELS),
        "lost_row_duration_ms": 8.0,
        "wireless_scale_gain": None,
        "sources": {},
        "computed_at": _now(),
    }
    live_path = attempt / "raw" / "wireless" / "continuous_eeg.csv"
    sd_files = sorted(path for path in (attempt / "raw" / "sd").glob("*") if path.is_file()) if (attempt / "raw" / "sd").is_dir() else []
    if not live_path.is_file():
        return base | _not_evaluated("no live recording")
    if not sd_files:
        return base | _not_evaluated("no SD card file attached")
    if len(sd_files) != 1:
        return base | _not_evaluated(f"{len(sd_files)} SD card files attached; exactly one expected")
    sd_path = sd_files[0]
    base["sources"] = {
        "wireless": {"path": live_path.relative_to(attempt).as_posix(), "digest": file_sha256(live_path)},
        "sd": {"path": sd_path.relative_to(attempt).as_posix(), "digest": file_sha256(sd_path)},
    }
    try:
        timestamps, live_uv = _read_live(live_path)
    except (OSError, ValueError, IndexError) as exc:
        return base | _not_evaluated(f"live recording unreadable: {exc}")
    try:
        inspection = inspect_openbci_cyton_daisy_sd(sd_path)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return base | _not_evaluated(f"SD card file unreadable by the stock parser: {exc}")
    card = np.rint(
        np.asarray([row.channel_values_uv[:8] for row in inspection.rows], dtype=np.float64)
        / OPENBCI_ADS1299_SCALE_UV
    ).astype(np.int64)
    lines = np.asarray([row.source_line_number for row in inspection.rows], dtype=np.int64)
    gains = (int(gain),) if gain is not None else CANDIDATE_GAINS
    last = None
    for candidate in gains:
        counts, integral = _counts_for_gain(live_uv, candidate)
        if not integral:
            continue
        result = match_wireless_to_sd(counts, card, timestamps=timestamps, sd_line_numbers=lines)
        if result["status"] == "evaluated":
            return base | {"wireless_scale_gain": candidate} | result
        last = result
    if last is None:
        return base | _not_evaluated(
            "unaligned: the live values are not whole ADC counts at any tested gain "
            + ", ".join(str(g) for g in gains)
        )
    return base | last


def write_wireless_discontinuities(attempt_dir: str | Path, *, gain: int | None = None) -> dict:
    """Compute and write ``derived/wireless_discontinuities.v1.json``; never touches ``raw/``."""

    attempt = Path(attempt_dir)
    record = evaluate_wireless_discontinuities(attempt, gain=gain)
    atomic_write_json(attempt.joinpath(*WIRELESS_DISCONTINUITIES_RELATIVE), record)
    return record


#: Tests set this to run the SD-import hook in the caller's thread. In service the
#: counter runs in its own daemon thread (a full Run takes about 13 s), so the
#: import itself is never slowed, blocked or changed by it.
RUN_IN_CALLER_THREAD = False


def record_wireless_discontinuities_safely(attempt_dir: str | Path) -> dict:
    """Write the record; on any failure write ``not_evaluated`` with the reason. Never raises."""

    attempt = Path(attempt_dir)
    if not attempt.is_dir():
        return _not_evaluated("Run directory not found")
    try:
        record = evaluate_wireless_discontinuities(attempt)
    except Exception as exc:  # noqa: BLE001 - record only: a counter fault must never escape
        logger.error("Wireless skip counter failed for %s: %s: %s", attempt, type(exc).__name__, exc)
        record = {
            "schema_version": WIRELESS_DISCONTINUITIES_SCHEMA,
            "record_only": True,
            "method": MATCH_METHOD,
            "computed_at": _now(),
            **_not_evaluated(f"counter failed: {type(exc).__name__}: {exc}"),
        }
    try:
        if attempt.is_dir():
            atomic_write_json(attempt.joinpath(*WIRELESS_DISCONTINUITIES_RELATIVE), record)
    except Exception as exc:  # noqa: BLE001
        logger.error("Wireless skip record could not be written for %s: %s", attempt, exc)
    return record


def schedule_wireless_discontinuities(attempt_dir: str | Path) -> threading.Thread | None:
    """The SD-import hook: compute the record off the import path. Never raises."""

    try:
        if RUN_IN_CALLER_THREAD:
            record_wireless_discontinuities_safely(attempt_dir)
            return None
        thread = threading.Thread(
            target=record_wireless_discontinuities_safely,
            args=(Path(attempt_dir),),
            name="wireless-skip-counter",
            daemon=True,
        )
        thread.start()
        return thread
    except Exception as exc:  # noqa: BLE001
        logger.error("Wireless skip counter could not be scheduled for %s: %s", attempt_dir, exc)
        return None


def wireless_skip_summary(record: dict) -> dict:
    """The compact block shown on the Run QC panel (record only, no verdict)."""

    evaluated = record.get("status") == "evaluated"
    return {
        "record_only": True,
        "status": "evaluated" if evaluated else "not_evaluated",
        "reason": None if evaluated else record.get("reason"),
        "event_count": record.get("event_count") if evaluated else None,
        "lost_row_count": record.get("lost_row_count") if evaluated else None,
        "line": wireless_skip_line(record),
    }


def wireless_skip_summary_for_attempt(registry, attempt: dict) -> dict:
    """``wireless_packet_skips`` for the ``main-run/qc`` payload. Never raises."""

    try:
        identifier = str(attempt.get("attempt_key") or attempt.get("run_id") or "")
        attempt_dir = registry.find_attempt_dir(identifier)
    except Exception:  # noqa: BLE001
        return wireless_skip_summary(_not_evaluated("Run directory not found"))
    return wireless_skip_summary(read_wireless_discontinuities(attempt_dir))


__all__ = [
    "MATCH_METHOD",
    "RUN_IN_CALLER_THREAD",
    "record_wireless_discontinuities_safely",
    "schedule_wireless_discontinuities",
    "wireless_skip_summary",
    "wireless_skip_summary_for_attempt",
    "WIRELESS_DISCONTINUITIES_RELATIVE",
    "WIRELESS_DISCONTINUITIES_SCHEMA",
    "evaluate_wireless_discontinuities",
    "match_wireless_to_sd",
    "read_wireless_discontinuities",
    "wireless_skip_line",
    "write_wireless_discontinuities",
]
