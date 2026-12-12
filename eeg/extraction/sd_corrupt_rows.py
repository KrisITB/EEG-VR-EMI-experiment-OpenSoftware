"""exact detection and repair of corrupt SD-card rows (stock firmware v3.1.2).

Why it exists (``docs/coordination/hardware_session_16/SD_CORRUPT_ROWS_CAUSE.md``, sections 8-9)
now and then the board reads one of its two ADS1299 chips at the wrong moment and
the rest of that chip's 24-byte read is the start of the *next* read, which begins
with the chip's 3-byte status word ``C0 00 00``. The card stores exactly what the
board formatted, so the row is well-formed text with one chip's channels wrong.

Detector (per row, per chip, over the chip's 192 channel bits, MSB first)

* arm A -- the status word ``C00000`` inside the 192 bits at any bit p, AND the
  bits that follow decode as a plausible next frame (up to 3 channels within
  ``PLAUSIBLE_COUNTS`` of the same channel in the last good row; if less than one
  whole channel follows, the visible top bits must match the last good row's top
  bits);
* arm B -- the chip's bits begin with the last k bits of ``C00000`` (1 <= k <= 23),
  the frame decoded from bit k is plausible, and the row as written is not;
* arm C -- the chip's 8 channels are all ``000000`` while the rows either side are
  not (a stream-restart row, counter 00 with every channel zero, is excluded).
* arm D (pm623; N pm627, the human researcher's decision; "at least one" pm630) -- 1 to 7
  of the chip's channels read exactly ``000000`` (the 24-bit zero word), the row is not
  already flagged by arm A or B, and on AT LEAST ONE zero channel BOTH neighbouring
  samples (the row before and the row after, same channel) are at least 1,000 uV from
  zero (``ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_UV``, in counts with the board's own scale).
  Other zero channels of the row may sit near zero (a channel whose normal level is
  within 1,000 uV of zero, e.g. ``OBCI_A3.TXT`` line 348893, Daisy CH15/CH16). A
  genuine sample can read 0 counts on a channel whose level sits near zero (about 285
  such samples in 36 million rows of the 68 card files on the host); the neighbour
  rule keeps those. The case that motivated it: a status word so late (bit 165) that
  only zeros follow it in the last channel (``OBCI_10.TXT`` line 332099, Daisy CH8).
  The neighbours are each row's own adjacent data rows, flagged or not (so two
  consecutive zeros on one channel are each other's neighbour and neither is flagged).
  Consecutive partly-zero rows are held as a run, capped like arm C (a run longer than
  ``ZERO_RUN_CAP_ROWS`` is a switched-off channel and is not flagged). A partly-zero row
  in a run of at most the cap is never a plausibility reference; once the run passes the
  cap its rows are references again. (Cap and reference rule: coordinator, pm623 lane C.)

Repair: linear interpolation, on the affected chip's channels only, between
the nearest good rows either side. The other chip is never touched. Two or more
consecutive corrupted rows make the epoch "not evaluable on SD".

The detector flags and describes; it never decides policy. It reads the card text
only, so it needs no live stream and can be rerun on any existing file.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Iterator

import numpy as np

# The board's count-to-uV scale (one definition, reused).
from eeg.acquisition.openbci_sd import OPENBCI_ADS1299_SCALE_UV

DETECTOR_ID = "d96_sd_corrupt_rows.v2"
REPAIR_METHOD = "linear_interpolation_affected_chip_channels_only"
NOT_EVALUABLE_CODE = "sd_epoch_not_evaluable_corrupt_rows"

STATUS_WORD_BITS = "1" + "1" + "0" * 22  # C00000
PLAUSIBLE_COUNTS = 65_536
#: Fewer visible bits than this after a late status word are too little evidence.
MIN_VISIBLE_BITS = 8
#: Arm C flags a run of all-zero chip rows only when it is at most this many rows
#: long and non-zero rows lie on both sides. A longer stretch is an absent or
#: switched-off chip, not a read error, and is left alone. Arm D applies the same
#: cap to a run of partly-zero chip rows.
ZERO_RUN_CAP_ROWS = 8
#: Arm D (pm627, the human researcher's N): on at least one zero channel (pm630) both
#: neighbours must be at least this far from zero. In counts, the first whole count at or above it.
ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_UV = 1000.0
ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_COUNTS = math.ceil(ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_UV / OPENBCI_ADS1299_SCALE_UV)
#: Per-file record-only warnings (no gating): more flagged rows than this, or any
#: flagged row away from a 512-byte card block boundary.
WARN_FLAGGED_ROWS_ABOVE = 5

DETECTOR_CONSTANTS = {
    "plausible_counts": PLAUSIBLE_COUNTS,
    "min_visible_bits_after_late_status_word": MIN_VISIBLE_BITS,
    "zero_run_cap_rows": ZERO_RUN_CAP_ROWS,
    "partly_zero_word": "000000",
    "zero_channel_neighbour_min_abs_uv": ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_UV,
    "zero_channel_neighbour_min_abs_counts": ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_COUNTS,
    "zero_channel_neighbour_policy": "at least one zero channel with both neighbours at least the threshold from zero; neighbours = adjacent data row on each side of each row, same channel, any row (flagged or not; across a %STOP AT/%START AT pair the row on the far side counts); non-data lines skipped; no row on one side: not flagged",
    "reference_row_policy": "most recent row not flagged, not all-zero and not in a partly-zero run within the zero-run cap on that chip, any age",
    "warn_flagged_rows_above": WARN_FLAGGED_ROWS_ABOVE,
    "status_word": "C00000",
}
KNOWN_MISSES = (
    "a switch so late that fewer than 8 bits follow the status word (status word starting at bit 161 or later of the chip's 192), unless arm D catches the zero channel it leaves",
    "a read that switches exactly at a channel boundary with the status word wholly outside the row",
    "a partly-zero chip row (1-7 channels exactly 000000) where every zero channel has a neighbouring sample (row before or row after, same channel) less than 1,000 uV from zero, including consecutive rows zero on the same channels; a row in a run of more than the zero-run cap partly-zero rows; or a row at either end of the file (arm D)",
    "a late status word followed only by bits that are not all zero, with fewer than 8 of them, or a status word starting at bit 167 or 168 (its own leading bits land in the last channel), so no zero channel results",
    "a stretch of all-zero chip rows longer than the zero-run cap (treated as an absent chip)",
    "a bit error inside the status word itself",
    "anything not in a chip's channel bits (hidden pauses, lost marker bytes, live losses)",
    "a status word that differs from C00000 (lead-off or impedance modes)",
)
CARD_BLOCK_BYTES = 512

CHIP_NAMES = ("cyton", "daisy")
CHIP_COLUMNS = {"cyton": slice(0, 8), "daisy": slice(8, 16)}


@dataclass(frozen=True)
class RawSdRow:
    """One physical data row, as text: counter and the two chips' 48 hex digits."""

    line_number: int
    byte_offset: int
    byte_length: int
    counter: int
    chips: tuple[str, str]


@dataclass(frozen=True)
class CorruptRow:
    line_number: int
    byte_offset: int
    counter: int
    chip: str
    arm: str
    decode_offset_bits: int | None
    block_position: str  # first / second (row after a 512-byte card block) / other
    byte_in_block: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SdScan:
    rows_scanned: int
    flagged: tuple[CorruptRow, ...]


def _signed(bits: str) -> int:
    value = int(bits, 2)
    return value - (1 << len(bits)) if bits[0] == "1" else value


def _chip_bits(hex48: str) -> str:
    return format(int(hex48, 16), "0192b")


def _chip_values(hex48: str) -> tuple[int, ...]:
    return tuple(_signed(_chip_bits(hex48)[24 * i:24 * i + 24]) for i in range(8))


def _frame_plausible(bits: str, start: int, reference: tuple[int, ...]) -> bool:
    available = (len(bits) - start) // 24
    if available >= 1:
        count = min(3, available)
        return all(
            abs(_signed(bits[start + 24 * i:start + 24 * i + 24]) - reference[i]) <= PLAUSIBLE_COUNTS
            for i in range(count)
        )
    visible = len(bits) - start
    if visible < MIN_VISIBLE_BITS:
        return False
    modulus = 1 << visible
    seen = int(bits[start:], 2)
    expected_top = (reference[0] & 0xFFFFFF) >> (24 - visible)
    delta = (seen - expected_top) % modulus
    delta = min(delta, modulus - delta)
    return delta <= max(1, PLAUSIBLE_COUNTS >> (24 - visible))


def _written_plausible(bits: str, reference: tuple[int, ...]) -> bool:
    return all(abs(_signed(bits[24 * i:24 * i + 24]) - reference[i]) <= PLAUSIBLE_COUNTS for i in range(3))


def _arm_a(bits: str, reference: tuple[int, ...]) -> int | None:
    position = bits.find(STATUS_WORD_BITS)
    while position != -1:
        if _frame_plausible(bits, position + 24, reference):
            return position
        position = bits.find(STATUS_WORD_BITS, position + 1)
    return None


def _arm_b(bits: str, reference: tuple[int, ...]) -> int | None:
    if _written_plausible(bits, reference):
        return None
    zeros = len(bits) - len(bits.lstrip("0"))
    candidates = list(range(1, min(zeros, 22) + 1))
    if bits.startswith("1" + "0" * 22):
        candidates.append(23)
    for k in candidates:
        if _frame_plausible(bits, k, reference):
            return k
    return None


def _block_position(byte_offset: int, byte_length: int) -> tuple[str, int]:
    in_block = byte_offset % CARD_BLOCK_BYTES
    if in_block < byte_length:
        return "first", in_block
    if in_block < 2 * byte_length:
        return "second", in_block
    return "other", in_block


def _hex_ok(text: str, width: int) -> bool:
    return len(text) == width and all(c in "0123456789abcdefABCDEF" for c in text)


def iter_raw_rows(path: str | Path) -> Iterator[RawSdRow]:
    """Stream data rows (20 or 17 comma fields) with 1-based file line numbers and byte offsets."""

    offset = 0
    with Path(path).open("rb") as handle:
        for line_number, raw in enumerate(handle, 1):
            start, offset = offset, offset + len(raw)
            text = raw.decode("ascii", errors="replace").strip().strip("\x00")
            if not text or text.startswith("%") or "," not in text:
                continue
            fields = text.split(",")
            if len(fields) not in (17, 20) or not _hex_ok(fields[0], 2):
                continue
            if not all(_hex_ok(value, 6) for value in fields[1:17]):
                continue
            yield RawSdRow(
                line_number, start, len(raw), int(fields[0], 16),
                ("".join(fields[1:9]), "".join(fields[9:17])),
            )


def detect_corrupt_rows(rows: Iterable[RawSdRow]) -> SdScan:
    """Apply the four arms to every row, in file order."""

    flagged: list[CorruptRow] = []
    # Reference for plausibility: per chip, the most recent row that is not flagged, not
    # all-zero and not in a partly-zero run within the zero-run cap, however old.
    last_good: list[tuple[int, ...] | None] = [None, None]
    # Arm C: per chip, the open run of all-zero rows and the non-zero row before it.
    zero_runs: list[list[RawSdRow]] = [[], []]
    before_run: list[RawSdRow | None] = [None, None]
    previous_nonzero: list[RawSdRow | None] = [None, None]
    count = 0

    # Arm D: per chip, the open run of partly-zero rows (1-7 channels exactly 000000) and
    # the row just before it (any row; None at the start of the file).
    partial_runs: list[list[RawSdRow]] = [[], []]
    partial_before: list[RawSdRow | None] = [None, None]
    previous_row: list[RawSdRow | None] = [None, None]
    caught_by_a_or_b: set[tuple[int, int]] = set()

    def zero(row: RawSdRow, chip: int) -> bool:
        return set(row.chips[chip]) == {"0"}

    def zero_channel_indices(row: RawSdRow, chip: int) -> list[int]:
        text = row.chips[chip]
        return [i for i in range(8) if text[6 * i:6 * i + 6] == "000000"]

    def far_from_zero(neighbour: RawSdRow, chip: int, channel: int) -> bool:
        return abs(_chip_values(neighbour.chips[chip])[channel]) >= ZERO_CHANNEL_NEIGHBOUR_MIN_ABS_COUNTS

    def close_partial(chip: int, after_row: RawSdRow | None) -> None:
        run, before = partial_runs[chip], partial_before[chip]
        if run and len(run) <= ZERO_RUN_CAP_ROWS:
            # pm627/pm630: each row's own neighbours -- the adjacent data rows, inside the run
            # or not; at least one zero channel must be far from zero on both sides.
            sequence = [before, *run, after_row]
            for position, member in enumerate(run, 1):
                left, right = sequence[position - 1], sequence[position + 1]
                channels = zero_channel_indices(member, chip)
                if (
                    left is not None and right is not None
                    and (member.line_number, chip) not in caught_by_a_or_b
                    and any(far_from_zero(left, chip, c) and far_from_zero(right, chip, c) for c in channels)
                ):
                    emit(member, chip, "D", None)
        partial_runs[chip] = []

    def restart(row: RawSdRow) -> bool:
        return row.counter == 0 and zero(row, 0) and zero(row, 1)

    def emit(row: RawSdRow, chip: int, arm: str, offset: int | None) -> None:
        position, in_block = _block_position(row.byte_offset, row.byte_length)
        flagged.append(CorruptRow(row.line_number, row.byte_offset, row.counter, CHIP_NAMES[chip], arm, offset, position, in_block))

    def close_run(chip: int, after_row: RawSdRow | None) -> None:
        run = zero_runs[chip]
        if run and before_run[chip] is not None and after_row is not None and len(run) <= ZERO_RUN_CAP_ROWS:
            for member in run:
                emit(member, chip, "C", None)
        zero_runs[chip] = []

    for row in rows:
        count += 1
        for chip in (0, 1):
            zeros = len(zero_channel_indices(row, chip))
            before_this, previous_row[chip] = previous_row[chip], row
            if 0 < zeros < 8:
                if not partial_runs[chip]:
                    partial_before[chip] = before_this
                if len(partial_runs[chip]) <= ZERO_RUN_CAP_ROWS:
                    # Past the cap the run is never evaluated; keep cap + 1 rows, not all.
                    partial_runs[chip].append(row)
            elif partial_runs[chip]:
                # An all-zero or restart row reads 0 on every channel, so it never passes the
                # neighbour rule; it closes the run like any other row.
                close_partial(chip, row)
            if zero(row, chip):
                if restart(row):
                    # A stream-restart row is not an error and breaks any open run.
                    zero_runs[chip] = []
                    before_run[chip] = None
                    previous_nonzero[chip] = None
                    continue
                if not zero_runs[chip]:
                    before_run[chip] = previous_nonzero[chip]
                zero_runs[chip].append(row)
                continue
            if zero_runs[chip]:
                close_run(chip, row)
            previous_nonzero[chip] = row
            # A partly-zero row is a reference only once its run is longer than the cap
            # (an absent channel); a shorter run may be arm D and never is one.
            may_reference = not zeros or len(partial_runs[chip]) > ZERO_RUN_CAP_ROWS
            reference = last_good[chip]
            if reference is None:
                if may_reference:
                    last_good[chip] = _chip_values(row.chips[chip])
                continue
            bits = _chip_bits(row.chips[chip])
            offset = _arm_a(bits, reference)
            arm = "A"
            if offset is None:
                offset = _arm_b(bits, reference)
                arm = "B"
            if offset is not None:
                emit(row, chip, arm, offset)
                caught_by_a_or_b.add((row.line_number, chip))
            elif may_reference:
                last_good[chip] = _chip_values(row.chips[chip])
    for chip in (0, 1):
        close_run(chip, None)
        partial_runs[chip] = []  # a run reaching the end of the file has no row after it
    flagged.sort(key=lambda item: (item.line_number, item.chip))
    return SdScan(count, tuple(flagged))


def scan_warnings(flagged: Iterable[CorruptRow]) -> list[str]:
    """Record-only per-file warnings (never a gate): many flags, or flags away from a card block boundary."""

    items = list(flagged)
    warnings = []
    if len(items) > WARN_FLAGGED_ROWS_ABOVE:
        warnings.append(f"flagged_rows_exceed_{WARN_FLAGGED_ROWS_ABOVE}: {len(items)} rows flagged in one file")
    away = sorted({item.line_number for item in items if item.block_position == "other"})
    if away:
        warnings.append(
            "flagged_rows_away_from_card_block_boundary: file lines " + ", ".join(map(str, away))
            + " (every known case lies within two rows of a 512-byte boundary; review these)"
        )
    return warnings


def scan_sd_file(path: str | Path) -> SdScan:
    return detect_corrupt_rows(iter_raw_rows(path))


def consecutive_runs(indices: Iterable[int]) -> list[list[int]]:
    """Group sorted integers into runs of consecutive values."""

    runs: list[list[int]] = []
    for value in sorted(set(int(v) for v in indices)):
        if runs and value == runs[-1][-1] + 1:
            runs[-1].append(value)
        else:
            runs.append([value])
    return runs


def repair_by_interpolation(
    values: np.ndarray,
    flagged_by_chip: dict[str, Iterable[int]],
) -> tuple[np.ndarray, list[dict]]:
    """Linearly interpolate each flagged chip's 8 channels across its flagged rows.

    ``flagged_by_chip`` maps ``"cyton"``/``"daisy"`` to row indices of ``values``
    (shape ``(rows, 16)``). Only that chip's columns change. A run touching the
    first or last row has no neighbour on one side and is left unrepaired and
    reported as such (it is never silently extrapolated).
    """

    repaired = np.array(values, dtype="<f8", copy=True)
    report: list[dict] = []
    total = len(repaired)
    for chip, indices in flagged_by_chip.items():
        columns = CHIP_COLUMNS[chip]
        for run in consecutive_runs(indices):
            left, right = run[0] - 1, run[-1] + 1
            entry = {"chip": chip, "rows": list(run), "run_length": len(run), "method": REPAIR_METHOD}
            if left < 0 or right >= total:
                report.append({**entry, "repaired": False, "reason": "no_good_neighbour_on_one_side"})
                continue
            for index in run:
                weight = (index - left) / (right - left)
                repaired[index, columns] = (1.0 - weight) * values[left, columns] + weight * values[right, columns]
            report.append({**entry, "repaired": True, "left_good_row": left, "right_good_row": right})
    return repaired, report


def epoch_sd_evaluability(start: int, end: int, flagged_rows: Iterable[int]) -> dict:
    """two or more consecutive corrupted rows make the epoch not evaluable on SD.

    ``flagged_rows`` are row indices (a row corrupt on either chip counts once).
    A run counts when any of its rows lies in ``[start, end)``, because the repair
    of a row in the slice would otherwise lean on corrupt neighbours outside it.
    """

    inside_runs = [
        run for run in consecutive_runs(flagged_rows)
        if any(start <= index < end for index in run)
    ]
    longest = max((len(run) for run in inside_runs), default=0)
    return {
        "sd_evaluability": "not_evaluable_on_sd" if longest >= 2 else "evaluable",
        "corrupt_rows_in_slice": sorted(index for run in inside_runs for index in run if start <= index < end),
        "longest_consecutive_run": longest,
    }
