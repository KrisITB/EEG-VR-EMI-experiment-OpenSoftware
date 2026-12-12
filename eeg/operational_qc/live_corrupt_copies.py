"""Live copies of corrupt card rows: P:115 "every channel valid" on the live stream (pm577).

The human researcher's decision (pm577, "Enforce on live stream"): the accepted-run conditions of
P:115 apply to the live stream too. The known board fault of P:184 (the board misreads one chip
during a slow card write) happens *before* the board splits its data into card and radio, so in
some cases (2 of 14 in the 24-Run campaign, and 10 Dec Run 8) the live stream carries the same bad
reading (``docs/coordination/hardware_session_16/SD_CORRUPT_ROWS_CAUSE.md``, section 3). A live
value that is a copy of a card reading the fixed P:184 detector flags as corrupt is not a valid
channel value.

How a copy is found -- from card evidence only, with no amplitude threshold and nothing tuned per
Run. The board sends one live row per two card rows, each live value being the truncated integer
mean of the two (``trunc_half_counts`` in ``eeg/acquisition/openbci_sd.py``; Cyton pairs card rows (even, odd),
Daisy (odd, even)). For each card row the D-96 detector flags on a chip, the two possible pair
means (flagged row with the row before it, and with the row after it) are formed in ADC counts. A
live row whose 8 values on that chip equal one of them exactly, to the count, is a copy. A clean
live row cannot match by chance (8 channels of 24-bit counts), and a live loss at that moment (the
usual case) leaves nothing to match, so sample losses never count here (P:115, P:186 unchanged).

This module finds the copies and repairs them. Which live rows are inside a retained epoch, and
the verdict, are in ``automation._epoch_source`` and the ``wireless_corrupt_card_row_copies`` hard
check of ``main_run``.

pm623 (the human researcher's decision, 12 Dec, policy v8): "an isolated copied live sample is
repaired in memory like the card row: interpolated between its neighbours on that chip's 8
channels, with the raw file unchanged and every repair reported; two or more consecutive copied
samples in a live epoch fail the Run (pair re-recorded); live cells keep all 24 epochs." The
repair is the card repair's own interpolation (``repair_by_interpolation``, reused, not copied);
the extraction applies it (:func:`repair_live_copies`) and lists it (:func:`live_row_repair_block`).
Consecutive means adjacent live rows (persisted row indices), a row copied on either chip
counting once, as for the card's "two or more in a row" (``epoch_sd_evaluability``); a run
counts for every epoch it touches, also when it crosses the epoch edge (PM ruling pm630).
"""

from __future__ import annotations

from pathlib import Path
from typing import Final, Iterable

import numpy as np

# The pairing identity's own helpers (one definition each; reused, not copied).
from eeg.acquisition.openbci_sd import (
    OPENBCI_ADS1299_CANDIDATE_GAINS as CANDIDATE_GAINS,
    OPENBCI_ADS1299_GAIN,
    OPENBCI_ADS1299_SCALE_UV,
    trunc_half_counts as _trunc_half,
)
from eeg.extraction.sd_corrupt_rows import (
    CHIP_COLUMNS,
    REPAIR_METHOD,
    _chip_values,
    consecutive_runs,
    iter_raw_rows,
    repair_by_interpolation,
)

CHECK_NAME: Final[str] = "wireless_corrupt_card_row_copies"
#: the per-epoch live evidence field the check reads (a list; empty when the epoch has none).
EVIDENCE_KEY: Final[str] = "corrupt_card_row_copies"
METHOD: Final[str] = "d96_flagged_card_row_pair_mean_exact_match.v1"
_CHIP_INDEX: Final[dict[str, int]] = {"cyton": 0, "daisy": 1}
#: policy v8 (pm623): two or more consecutive copied live rows in one retained epoch.
CONSECUTIVE_REASON_CODE: Final[str] = "live_consecutive_corrupt_copies"
#: the manifest block of the extraction that lists every live repair.
REPAIR_BLOCK_KEY: Final[str] = "live_row_repairs"


def _card_candidates(sd_path: Path, flagged: list[dict]) -> list[dict]:
    """For each flagged (row, chip): the pair means with the row before and the row after."""

    wanted: dict[int, list[dict]] = {}
    for item in flagged:
        chip = item.get("chip")
        if chip not in _CHIP_INDEX:
            raise ValueError(f"D-96 flagged row at file line {item.get('line_number')} names an unknown chip {chip!r}")
        if not isinstance(item.get("line_number"), int) or isinstance(item.get("line_number"), bool):
            raise ValueError(f"D-96 flagged row names no card file line: {item!r}")
        wanted.setdefault(int(item["line_number"]), []).append(item)
    last_line = max(wanted)
    candidates: list[dict] = []
    previous = None
    pending: list[tuple[object, object]] = []  # (flagged raw row, row before) awaiting the next row
    reached: set[int] = set()
    for row in iter_raw_rows(sd_path):
        for flagged_row, before in pending:
            _add(candidates, wanted[flagged_row.line_number], before, flagged_row, row)
            reached.add(flagged_row.line_number)
        pending = []
        if row.line_number in wanted:
            pending.append((row, previous))
        previous = row
        if row.line_number > last_line and not pending:
            break
    for flagged_row, before in pending:  # a flagged last row has no row after it
        _add(candidates, wanted[flagged_row.line_number], before, flagged_row, None)
        reached.add(flagged_row.line_number)
    missing = sorted(set(wanted) - reached)
    if missing:
        raise ValueError(f"D-96 flagged card line(s) {missing[:5]} are not data rows of {sd_path.name}")
    return candidates


def _add(candidates: list[dict], items: list[dict], before, row, after) -> None:
    for item in items:
        chip = _CHIP_INDEX[item["chip"]]
        bad = np.asarray(_chip_values(row.chips[chip]), dtype=np.int64)
        for label, neighbour in (("previous_and_flagged", before), ("flagged_and_next", after)):
            if neighbour is None:
                continue
            mean = _trunc_half(bad + np.asarray(_chip_values(neighbour.chips[chip]), dtype=np.int64))
            if len(np.unique(mean)) == 1:
                continue  # a flat mean (all channels equal) is not specific enough to name a row
            candidates.append({
                "chip": item["chip"],
                "sd_line_number": int(item["line_number"]),
                "sd_counter": int(item["counter"]),
                "sd_pair": label,
                "mean": mean,
            })


def live_copies_of_flagged_card_rows(
    live_values_uv: np.ndarray,
    sd_path: str | Path,
    flagged: Iterable[dict],
    *,
    gains: tuple[int, ...] = CANDIDATE_GAINS,
    require_count_scale: bool = True,
) -> dict[int, list[dict]] | None:
    """Live row index -> the flagged card rows it is an exact radio copy of (empty: none).

    ``live_values_uv`` is the live stream as recorded (rows x 16 µV, CH1..CH16). ``flagged`` is
    the D-96 detector's listing (``ScientificRows.sd_repairs`` or ``CorruptRow.to_dict()``: chip,
    line_number, counter). With nothing flagged the card file is not read.

    A live row is compared at each candidate gain at which that row's values are whole ADC
    counts (within 1e-3 count). The exact identity presumes the live stream is the board's counts
    (real Cyton+Daisy live values are whole counts to 5e-10, SD_CORRUPT_ROWS_CAUSE.md section 3):
    with ``require_count_scale`` (the physical stock card, eeg-review F2) a flagged chip whose live
    columns are whole counts at none of the candidate gains on every row cannot be checked.

    ``None`` means "could not be checked": a row is flagged but the live stream is not a matrix
    with the chip's columns, or (``require_count_scale``) is not on a count scale. The caller then
    records no list, and the Main QC check fails closed ("not checked"). A flagged card line that
    the card file does not contain raises ``ValueError`` (QC not evaluable).
    """

    items = [dict(item) for item in flagged or ()]
    if not items:
        return {}
    live = np.asarray(live_values_uv, dtype=np.float64)
    candidates = _card_candidates(Path(sd_path), items)
    copies: dict[int, list[dict]] = {}
    for chip, columns in CHIP_COLUMNS.items():
        chip_candidates = [item for item in candidates if item["chip"] == chip]
        if not chip_candidates:
            continue
        if live.ndim != 2 or live.shape[1] < columns.stop or not len(live):
            return None
        scale_found = False
        for gain in gains:
            # µV per count at this gain (the card scale is the stock gain-24 one)
            raw = live[:, columns] / (OPENBCI_ADS1299_SCALE_UV * OPENBCI_ADS1299_GAIN / gain)
            counts = np.rint(raw)
            whole = np.all(np.abs(raw - counts) < 1e-3, axis=1)
            scale_found = scale_found or bool(whole.all())
            counts = counts.astype(np.int64)
            for candidate in chip_candidates:
                for row in np.flatnonzero(whole & np.all(counts == candidate["mean"], axis=1)):
                    entry = {key: value for key, value in candidate.items() if key != "mean"}
                    entry |= {"wireless_row_index": int(row), "live_gain": int(gain), "method": METHOD}
                    if entry not in copies.setdefault(int(row), []):
                        copies[int(row)].append(entry)
            # every candidate gain is tried: a higher gain also gives whole numbers for a lower
            # true gain, and only the true scale can match the card to the count
        if require_count_scale and not scale_found:
            return None
    return {row: copies[row] for row in sorted(copies)}


def longest_consecutive_copy_run(rows: Iterable[int]) -> int:
    """Longest run of adjacent live rows among ``rows`` (a row on both chips counts once)."""

    return max((len(run) for run in consecutive_runs(rows)), default=0)


def copy_rows_touching(rows: Iterable[int], start: int, end: int) -> list[int]:
    """Every copied live row of each run of adjacent copies that touches ``[start, end)``.

    PM ruling pm630 (option (b), "aligned with the card rule"): a run counts for an epoch when
    any of its rows lies inside it, as in the card's ``epoch_sd_evaluability``, so a run crossing
    the epoch edge is judged by its whole length (its repair leans on the rows past the edge).
    """

    return [row for run in consecutive_runs(rows) if any(start <= row < end for row in run) for row in run]


def repair_live_copies(
    values_uv: np.ndarray, copies: dict[int, list[dict]] | None,
) -> tuple[np.ndarray, list[dict]]:
    """Repair every copied live row in memory, chip by chip; list each repair (pm623).

    The copied row's 8 values on the copied chip are linearly interpolated between the nearest
    live rows that are not copies on that chip (``repair_by_interpolation``, the card repair's
    own function). The other chip and every other row are unchanged, and so is the input array
    (and the raw file it was read from). A copy with no live neighbour on one side is listed
    unrepaired, never extrapolated. ``copies`` is ``live_copies_of_flagged_card_rows``'s result;
    ``None`` (not checked) and ``{}`` repair nothing.
    """

    values = np.asarray(values_uv, dtype="<f8")
    by_chip: dict[str, set[int]] = {}
    lines: dict[tuple[int, str], set[int]] = {}
    for row, items in dict(copies or {}).items():
        for item in items:
            by_chip.setdefault(item["chip"], set()).add(int(row))
            lines.setdefault((int(row), item["chip"]), set()).add(int(item["sd_line_number"]))
    if not by_chip:
        return np.array(values, dtype="<f8", copy=True), []
    repaired, runs = repair_by_interpolation(values, {chip: sorted(rows) for chip, rows in by_chip.items()})
    repairs: list[dict] = []
    for run in runs:
        columns = CHIP_COLUMNS[run["chip"]]
        for row in run["rows"]:
            entry = {
                "wireless_row_index": int(row),
                "chip": run["chip"],
                "sd_line_numbers": sorted(lines[(int(row), run["chip"])]),
                "repaired": bool(run["repaired"]),
                "run_length": int(run["run_length"]),
                "method": run["method"],
                "copy_method": METHOD,
            }
            if run["repaired"]:
                entry |= {
                    "left_live_row": int(run["left_good_row"]),
                    "right_live_row": int(run["right_good_row"]),
                    # the largest change the repair made on the chip's 8 channels (µV)
                    "largest_step_uv": float(np.max(np.abs(values[row, columns] - repaired[row, columns]))),
                }
            else:
                entry["reason"] = run["reason"]
            repairs.append(entry)
    repairs.sort(key=lambda item: (item["wireless_row_index"], item["chip"]))
    return repaired, repairs


def live_row_repair_block(
    copies: dict[int, list[dict]] | None,
    repairs: list[dict],
    windows: Iterable[tuple[int, int, int]],
) -> dict:
    """The extraction manifest's record of every live repair (pm623).

    ``windows`` are the retained live epochs as (sequence index, start, end), half-open persisted
    row bounds. Each repair names the epoch it lies in (``None``: outside every epoch).
    ``consecutive_copy_sequence_indices`` are the epochs holding two or more copied rows in a row
    (Main QC fails those; the extraction records them and drops nothing).
    """

    windows = [(int(index), int(start), int(end)) for index, start, end in windows]

    def _epoch(row: int):
        return next((index for index, start, end in windows if start <= row < end), None)

    listed = [dict(item, sequence_index=_epoch(item["wireless_row_index"])) for item in repairs]
    consecutive = sorted(
        index for index, start, end in windows
        if longest_consecutive_copy_run(copy_rows_touching(copies or {}, start, end)) >= 2
    )
    return {
        "method": REPAIR_METHOD,
        "copy_method": METHOD,
        "checked": copies is not None,
        "rows_repaired": sum(1 for item in listed if item["repaired"]),
        "rows_not_repaired": sum(1 for item in listed if not item["repaired"]),
        "consecutive_copy_sequence_indices": consecutive,
        "repairs": listed,
    }


__all__ = [
    "CHECK_NAME", "CONSECUTIVE_REASON_CODE", "EVIDENCE_KEY", "METHOD", "REPAIR_BLOCK_KEY",
    "copy_rows_touching", "live_copies_of_flagged_card_rows", "live_row_repair_block",
    "longest_consecutive_copy_run",
    "repair_live_copies",
]
