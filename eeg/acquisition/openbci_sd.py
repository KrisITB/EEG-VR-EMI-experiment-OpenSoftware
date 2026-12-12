"""Production parser for stock OpenBCI Cyton+Daisy SD text files.

The stock OpenBCI ``DefaultBoard`` firmware writes one comma-separated HEX
row per 250-Hz ADS sample: an 8-bit sample counter, sixteen signed 24-bit EEG
words when Daisy is present, with three signed 16-bit AUX words appended when
firmware marks AUX/accelerometer data available for that sample. Marker mode
places the injected ASCII marker in AUX1 and makes AUX available every sample.
This is the physical format defined by OpenBCI's ``SD_Card_Stuff.ino``; it is
intentionally separate from the synthetic/provisional CSV format under
``emulators``.

Cyton firmware v3.1.2 can also insert a two-line stream-boundary bookkeeping
record into the same byte stream: a literal ``%START AT`` or ``%STOP AT`` line
followed immediately by one eight-HEX-digit ``millis()`` value. These are
firmware records, not EEG rows. Manual ``j`` close can also leave one final
in-progress ASCII EEG row fragment because v3.1.2 writes completed 512-byte
cache blocks without flushing its current partial cache on close; the cut can
fall anywhere in the row, AUX words included (see
``looks_like_v312_terminal_partial``, the one rule every SD reader shares).
The same unflushed block can instead cut a final stream-boundary stamp (inside
its label, right after it, or inside its value); that cut is recorded as
``terminal_partial_stamp`` truncation evidence, never as a board time.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Iterable

import numpy as np

from eeg.contracts.canonical_json import file_sha256
from emulators.semantic_event_normalization import (
    MarkerByteObservation,
    NormalizationResult,
    SourcePath,
    normalize_marker_observations,
)


OPENBCI_SD_SAMPLE_RATE_HZ = 250.0
OPENBCI_ADS1299_VREF_V = 4.5
OPENBCI_ADS1299_GAIN = 24
OPENBCI_ADS1299_SCALE_UV = (
    OPENBCI_ADS1299_VREF_V / OPENBCI_ADS1299_GAIN / ((2**23) - 1)
) * 1_000_000.0
#: Candidate ADS1299 gains a live µV scale is tested against (evidence, not assumption).
#: Shared by the wireless skip counter and the live corrupt-copy check (one definition).
OPENBCI_ADS1299_CANDIDATE_GAINS: Final[tuple[int, ...]] = (24, 12, 8, 6, 4, 2, 1)
OPENBCI_CYTON_DAISY_CHANNEL_COUNT = 16
OPENBCI_AUX_WORD_COUNT = 3
OPENBCI_V312_STREAM_BOUNDARY_LABELS = frozenset({"%START AT", "%STOP AT"})

_HEX = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True)
class OpenBCICytonSDRow:
    """One exact physical SD row plus source and continuity provenance."""

    frame_index: int
    board_sample_counter: int
    channel_values_uv: tuple[float, ...]
    raw_aux_words: tuple[int, ...]
    source_line_number: int
    source_file_sha256: str
    continuous_from_previous: bool | None

    def __post_init__(self) -> None:
        if len(self.channel_values_uv) != OPENBCI_CYTON_DAISY_CHANNEL_COUNT:
            raise ValueError("A physical Cyton+Daisy SD row must contain 16 EEG channels")
        if len(self.raw_aux_words) not in {0, OPENBCI_AUX_WORD_COUNT}:
            raise ValueError("A physical Cyton+Daisy SD row must contain zero or three AUX words")
        if not 0 <= int(self.board_sample_counter) <= 255:
            raise ValueError("Cyton SD sample counter must be an unsigned byte")
        if any(not math.isfinite(value) for value in self.channel_values_uv):
            raise ValueError("Cyton SD EEG values must be finite")

    @property
    def marker_byte(self) -> int | None:
        """Return marker-mode AUX1, or ``None`` when this row has no AUX."""

        return int(self.raw_aux_words[0]) & 0xFF if self.raw_aux_words else None


@dataclass(frozen=True)
class OpenBCICytonSDStreamBoundaryStamp:
    """One exact v3.1.2 stream stamp plus its firmware ``millis`` value."""

    label: str
    millis_u32: int
    source_line_number: int
    value_source_line_number: int

    def __post_init__(self) -> None:
        if self.label not in OPENBCI_V312_STREAM_BOUNDARY_LABELS:
            raise ValueError(f"Unsupported Cyton SD stream-boundary label: {self.label!r}")
        if not 0 <= int(self.millis_u32) <= 0xFFFFFFFF:
            raise ValueError("Cyton SD stream-boundary millis value must be uint32")
        if int(self.value_source_line_number) != int(self.source_line_number) + 1:
            raise ValueError("Cyton SD stream-boundary value must immediately follow its label")


@dataclass(frozen=True)
class OpenBCICytonSDTerminalPartial:
    """A narrowly recognized final stock row interrupted by v3.1.2 manual close."""

    source_line_number: int
    observed_column_count: int
    source_sample_identity: str


@dataclass(frozen=True)
class OpenBCICytonSDTerminalPartialStamp:
    """A final v3.1.2 stream-boundary stamp cut by the unflushed close block.

    Truncation evidence only: it carries no ``millis`` value and is never a
    board time. ``label`` is the full label when its text is complete, else
    ``None``; ``observed_value_prefix`` is the 0-7 HEX digits that were
    persisted after the label. ``trimmed_byte_count``/``trimmed_text`` are the
    exact bytes set aside (label line start to content end), so the trim is
    never silent.
    """

    source_line_number: int
    label: str | None
    observed_label_text: str
    observed_value_prefix: str
    trimmed_byte_count: int
    trimmed_text: str
    source_sample_identity: str


@dataclass(frozen=True)
class OpenBCICytonSDInspection:
    """Complete scientific rows plus explicitly classified stock non-data records."""

    rows: tuple[OpenBCICytonSDRow, ...]
    terminal_partial: OpenBCICytonSDTerminalPartial | None
    stream_boundary_stamps: tuple[OpenBCICytonSDStreamBoundaryStamp, ...] = ()
    terminal_partial_stamp: OpenBCICytonSDTerminalPartialStamp | None = None


def trunc_half_counts(total: np.ndarray) -> np.ndarray:
    """C integer ``/ 2``: truncation toward zero.

    The board forms each live (radio) value as the C integer mean of two card rows; this is
    that division, in ADC counts.
    """

    return np.where(total >= 0, total // 2, -((-total) // 2))


def _signed_hex(value: str, bits: int) -> int:
    text = str(value).strip()
    width = bits // 4
    if len(text) != width or any(char not in _HEX for char in text):
        raise ValueError(f"Expected exactly {width} HEX digits")
    number = int(text, 16)
    return number - (1 << bits) if number & (1 << (bits - 1)) else number


def _uint32_hex(value: str) -> int:
    text = str(value).strip()
    if len(text) != 8 or any(char not in _HEX for char in text):
        raise ValueError("Cyton v3.1.2 stream-boundary millis value must contain exactly eight HEX digits")
    return int(text, 16)


# Exact HEX width of each stock row field, in firmware write order: the
# sample counter, sixteen EEG words, then three AUX words when present.
OPENBCI_SD_FIELD_HEX_WIDTHS = (
    (2,) + (6,) * OPENBCI_CYTON_DAISY_CHANNEL_COUNT + (4,) * OPENBCI_AUX_WORD_COUNT
)


def looks_like_v312_terminal_partial(parts: tuple[str, ...]) -> bool:
    """Recognize a stock row cut at an arbitrary byte by the v3.1.2 close.

    Firmware v3.1.2 ``closeSDfile()`` never flushes the final partial 512-byte
    cache block, so every real card file ends with its last row cut wherever
    the block boundary falls: inside the counter, any EEG word, any AUX word,
    right after a comma, or just before the row terminator. The fragment is a
    byte prefix of one stock row, so every token before the last must be a
    complete field of its exact width (2-HEX counter, 6-HEX EEG, 4-HEX AUX) and
    the last token must be a HEX prefix of its field (empty only after a
    comma). Callers apply this only to the final non-NUL content of a file.
    This is the one shared rule for every SD reader in the codebase.
    """

    if not 1 <= len(parts) <= len(OPENBCI_SD_FIELD_HEX_WIDTHS):
        return False
    for value, width in zip(parts[:-1], OPENBCI_SD_FIELD_HEX_WIDTHS):
        if len(value) != width or any(char not in _HEX for char in value):
            return False
    final = parts[-1]
    final_width = OPENBCI_SD_FIELD_HEX_WIDTHS[len(parts) - 1]
    if len(parts) == 1 and not final:
        return False
    return len(final) <= final_width and all(char in _HEX for char in final)


def decode_cyton_daisy_sd_tokens(
    tokens: Iterable[str],
    *,
    frame_index: int,
    source_line_number: int,
    source_digest: str,
    previous_counter: int | None,
) -> OpenBCICytonSDRow:
    """Decode one exact stock-firmware Cyton+Daisy SD HEX row."""

    parts = tuple(str(value).strip() for value in tokens)
    expected_without_aux = 1 + OPENBCI_CYTON_DAISY_CHANNEL_COUNT
    expected_with_aux = expected_without_aux + OPENBCI_AUX_WORD_COUNT
    if len(parts) not in {expected_without_aux, expected_with_aux}:
        raise ValueError(
            f"Expected {expected_without_aux} or {expected_with_aux} Cyton+Daisy SD columns, "
            f"found {len(parts)}"
        )
    if len(parts[0]) != 2 or any(char not in _HEX for char in parts[0]):
        raise ValueError("Cyton SD sample counter must contain exactly two HEX digits")
    counter = int(parts[0], 16)
    channels = tuple(
        float(_signed_hex(value, 24)) * OPENBCI_ADS1299_SCALE_UV
        for value in parts[1:17]
    )
    aux = tuple(_signed_hex(value, 16) for value in parts[17:20]) if len(parts) == 20 else ()
    continuous = None if previous_counter is None else counter == (previous_counter + 1) % 256
    return OpenBCICytonSDRow(
        frame_index=int(frame_index),
        board_sample_counter=counter,
        channel_values_uv=channels,
        raw_aux_words=aux,
        source_line_number=int(source_line_number),
        source_file_sha256=str(source_digest),
        continuous_from_previous=continuous,
    )


V312_SD_CACHE_BLOCK_BYTES = 512


def looks_like_v312_terminal_partial_stamp_value(value: str) -> bool:
    """A stamp ``millis`` value cut by the v3.1.2 close: 1-7 HEX digits.

    Like ``looks_like_v312_terminal_partial`` this is a byte-prefix rule and
    callers apply it only to the final, unterminated non-NUL content of a file.
    """

    return 1 <= len(value) < 8 and all(char in _HEX for char in value)


def looks_like_v312_terminal_partial_stamp_label(value: str) -> bool:
    """A stamp label cut by the v3.1.2 close: a proper byte prefix of a label."""

    return bool(value) and any(
        label.startswith(value) and label != value for label in OPENBCI_V312_STREAM_BOUNDARY_LABELS
    )


def _terminal_partial_stamp(
    line_number: int,
    *,
    label: str | None,
    observed_label_text: str,
    observed_value_prefix: str,
    content: str,
) -> OpenBCICytonSDTerminalPartialStamp | None:
    """The cut closing stamp starting at ``line_number``, or ``None`` if not allowed.

    Allowed only when (a) the file's non-NUL content ends exactly on a 512-byte
    block boundary, as v3.1.2 guarantees (it persists whole cache blocks only;
    every real card file seen ends so), and (b) the whole trimmed trailer, from
    the start of its label line to the content end, lies inside that final
    written block. Callers already restrict it to the final non-NUL content.
    """

    content_bytes = len(content.encode("utf-8"))
    if content_bytes == 0 or content_bytes % V312_SD_CACHE_BLOCK_BYTES:
        return None
    trailer = "".join(content.splitlines(keepends=True)[line_number - 1 :])
    trimmed_bytes = len(trailer.encode("utf-8"))
    if trimmed_bytes > V312_SD_CACHE_BLOCK_BYTES:
        return None
    return OpenBCICytonSDTerminalPartialStamp(
        source_line_number=line_number,
        label=label,
        observed_label_text=observed_label_text,
        observed_value_prefix=observed_value_prefix,
        trimmed_byte_count=trimmed_bytes,
        trimmed_text=trailer,
        source_sample_identity=f"physical-line:{line_number}:terminal-partial-stamp",
    )


def _terminal_partial(line_number: int, parts: tuple[str, ...]) -> OpenBCICytonSDTerminalPartial:
    return OpenBCICytonSDTerminalPartial(
        source_line_number=line_number,
        observed_column_count=len(parts),
        source_sample_identity=f"physical-line:{line_number}:terminal-partial",
    )


def inspect_openbci_cyton_daisy_sd(path: str | Path) -> OpenBCICytonSDInspection:
    """Decode physical stock rows and preserve exact v3.1.2 non-data evidence."""

    source = Path(path)
    digest = file_sha256(source)
    rows: list[OpenBCICytonSDRow] = []
    stream_boundary_stamps: list[OpenBCICytonSDStreamBoundaryStamp] = []
    terminal_partial: OpenBCICytonSDTerminalPartial | None = None
    terminal_partial_stamp: OpenBCICytonSDTerminalPartialStamp | None = None
    previous_counter: int | None = None
    pending_stamp: tuple[str, int] | None = None

    with source.open("r", encoding="utf-8", errors="strict", newline="") as handle:
        content = handle.read().rstrip("\x00")
        source_lines = content.splitlines()
        meaningful = [index for index, value in enumerate(source_lines) if value.strip()]
        last_meaningful_index = meaningful[-1] if meaningful else -1
        # Firmware ends every row with ``\n``. Final non-NUL content without
        # one was necessarily cut by the v3.1.2 close, even when its tokens
        # happen to form a complete-looking 17- or 20-column row (a cut right
        # after EEG16, or just before the terminator).
        unterminated_final_index = (
            len(source_lines) - 1
            if source_lines and not content.endswith(("\n", "\r"))
            else None
        )
        for source_index, raw_line in enumerate(source_lines):
            line_number = source_index + 1
            line = raw_line.strip().strip("\x00")

            if pending_stamp is not None:
                label, label_line = pending_stamp
                # The v3.1.2 close can cut the final stamp's value; only the
                # unterminated final non-NUL content may be such a cut.
                cut = (
                    _terminal_partial_stamp(
                        label_line,
                        label=label,
                        observed_label_text=label,
                        observed_value_prefix=line,
                        content=content,
                    )
                    if source_index == unterminated_final_index
                    and looks_like_v312_terminal_partial_stamp_value(line)
                    else None
                )
                if cut is not None:
                    terminal_partial_stamp = cut
                    pending_stamp = None
                    continue
                try:
                    millis_u32 = _uint32_hex(line)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid Cyton v3.1.2 stream-boundary value at line {line_number} "
                        f"after {label!r} on line {label_line}: {exc}"
                    ) from exc
                stream_boundary_stamps.append(
                    OpenBCICytonSDStreamBoundaryStamp(
                        label=label,
                        millis_u32=millis_u32,
                        source_line_number=label_line,
                        value_source_line_number=line_number,
                    )
                )
                pending_stamp = None
                continue

            if not line:
                continue
            if line in OPENBCI_V312_STREAM_BOUNDARY_LABELS:
                pending_stamp = (line, line_number)
                continue
            if (
                source_index == unterminated_final_index
                and looks_like_v312_terminal_partial_stamp_label(line)
            ):
                cut = _terminal_partial_stamp(
                    line_number,
                    label=None,
                    observed_label_text=line,
                    observed_value_prefix="",
                    content=content,
                )
                if cut is not None:
                    terminal_partial_stamp = cut
                    continue
            if line.startswith("%"):
                # Stock comment/header/footer metadata remain non-scientific text.
                # Stream-boundary stamps are handled above because their following
                # eight-HEX line must never be mistaken for an EEG row.
                continue

            parts = tuple(value.strip() for value in line.split(","))
            # v3.1.2 writes full 512-byte cache blocks as they fill and its
            # close never flushes the current partial cache, so the final
            # persisted block ends mid-row. That fragment is non-scientific
            # close evidence, accepted only as the final non-NUL content and
            # only when it is a byte prefix of one stock row.
            if (
                source_index == unterminated_final_index
                and looks_like_v312_terminal_partial(parts)
            ):
                terminal_partial = _terminal_partial(line_number, parts)
                continue
            try:
                row = decode_cyton_daisy_sd_tokens(
                    parts,
                    frame_index=len(rows),
                    source_line_number=line_number,
                    source_digest=digest,
                    previous_counter=previous_counter,
                )
            except ValueError as exc:
                if source_index == last_meaningful_index and looks_like_v312_terminal_partial(parts):
                    terminal_partial = _terminal_partial(line_number, parts)
                    continue
                raise ValueError(f"Invalid physical Cyton+Daisy SD row at line {line_number}: {exc}") from exc
            rows.append(row)
            previous_counter = row.board_sample_counter

    if pending_stamp is not None:
        label, label_line = pending_stamp
        # A complete label as the file's last line (with or without its
        # newline) is the close cutting the stamp before any value digit.
        cut = (
            _terminal_partial_stamp(
                label_line,
                label=label,
                observed_label_text=label,
                observed_value_prefix="",
                content=content,
            )
            if label_line == len(source_lines)
            else None
        )
        if cut is not None:
            terminal_partial_stamp = cut
            pending_stamp = None
    if pending_stamp is not None:
        label, label_line = pending_stamp
        raise ValueError(
            f"Cyton v3.1.2 stream-boundary label {label!r} at line {label_line} "
            "is missing its immediate eight-HEX millis value"
        )
    if not rows:
        raise ValueError("Physical Cyton+Daisy SD file contains no data rows")
    return OpenBCICytonSDInspection(
        rows=tuple(rows),
        terminal_partial=terminal_partial,
        stream_boundary_stamps=tuple(stream_boundary_stamps),
        terminal_partial_stamp=terminal_partial_stamp,
    )


@dataclass(frozen=True)
class OpenBCICytonSDStretch:
    """One unbroken card stretch: rows with no stream stop/start and no counter break.

    ``first_row``/``end_row`` are half-open row ordinals (``frame_index``), the
    SD sample coordinate Phase 4B fits against.
    """

    index: int
    first_row: int
    end_row: int
    first_source_line: int
    last_source_line: int
    opened_by: str

    @property
    def row_count(self) -> int:
        return self.end_row - self.first_row

    def contains(self, row: int) -> bool:
        return self.first_row <= int(row) < self.end_row

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "first_row": self.first_row,
            "end_row": self.end_row,
            "row_count": self.row_count,
            "first_source_line": self.first_source_line,
            "last_source_line": self.last_source_line,
            "opened_by": self.opened_by,
        }


def sd_unbroken_stretches(
    inspection: OpenBCICytonSDInspection,
) -> tuple[OpenBCICytonSDStretch, ...]:
    """Split a card's rows at every v3.1.2 stream stamp and every counter break.

    A ``%START AT``/``%STOP AT`` record marks a stream stop/start: card time
    stops while host time runs, so rows on either side cannot share one
    SD-to-host line. A sample-counter break inside a stamp-free run is a
    lost or repeated row and breaks the stretch too.
    """

    rows = inspection.rows
    lines = [row.source_line_number for row in rows]
    cuts: dict[int, str] = {}
    for stamp in inspection.stream_boundary_stamps:
        position = bisect.bisect_left(lines, stamp.source_line_number)
        if 0 < position < len(rows):
            cuts.setdefault(position, "stream_stamp")
    for position, row in enumerate(rows):
        if position and row.continuous_from_previous is False:
            cuts.setdefault(position, "counter_break")
    edges = [0, *sorted(cuts), len(rows)]
    stretches = []
    for first, end in zip(edges, edges[1:]):
        stretches.append(OpenBCICytonSDStretch(
            index=len(stretches),
            first_row=first,
            end_row=end,
            first_source_line=rows[first].source_line_number,
            last_source_line=rows[end - 1].source_line_number,
            opened_by=cuts.get(first, "file_start"),
        ))
    return tuple(stretches)


SD_STRETCH_SPAN_ERROR = "sd_stretch_span"


def select_run_fit_stretch(
    stretches: tuple[OpenBCICytonSDStretch, ...],
    sd_events: Iterable,
) -> dict:
    """Pick the one unbroken stretch holding every SD CONDITION_ONSET anchor.

    Each retained slice starts at its condition onset, so the stretch that
    holds the Run's slices is the stretch holding the onset anchors. Onsets in
    more than one stretch, or none at all, is a named failure carrying the
    per-stretch counts; there is no fallback to a whole-file fit.
    """

    onsets = sorted(
        int(event.sd_sample_index)
        for event in sd_events
        if getattr(event, "checksum_valid", False)
        and getattr(getattr(event, "frame_type", None), "name", None) == "CONDITION_ONSET"
        and event.sd_sample_index is not None
    )
    counts: dict[int, int] = {}
    for row in onsets:
        stretch = next((item for item in stretches if item.contains(row)), None)
        if stretch is not None:
            counts[stretch.index] = counts.get(stretch.index, 0) + 1
    summary = {
        "stretch_count": len(stretches),
        "condition_onset_anchor_count": len(onsets),
        "onset_anchors_per_stretch": {str(key): value for key, value in sorted(counts.items())},
    }
    if len(counts) != 1:
        by_index = {item.index: item for item in stretches}
        listing = ", ".join(
            f"{key}: {value} (opened by {by_index[key].opened_by})"
            for key, value in sorted(counts.items())
        ) or "none"
        return {
            **summary,
            "status": "failed",
            "error": SD_STRETCH_SPAN_ERROR,
            "stretch": None,
            "stretches_with_anchors": [
                {"index": key, "anchors": value, "opened_by": by_index[key].opened_by}
                for key, value in sorted(counts.items())
            ],
            "reason": (
                f"The Run's {len(onsets)} SD CONDITION_ONSET anchors fall in "
                f"{len(counts)} unbroken SD stretches (stretch index: anchor count — "
                f"{listing}) of {len(stretches)}; one SD-to-host line cannot cross a "
                "stream stop/start (D-76)"
            ),
        }
    chosen = stretches[next(iter(counts))]
    return {**summary, "status": "selected", "error": None, "stretch": chosen.to_dict(), "reason": None}


def parse_openbci_cyton_daisy_sd(path: str | Path) -> tuple[OpenBCICytonSDRow, ...]:
    """Parse only complete physical 16-channel stock Cyton+Daisy SD rows."""

    return inspect_openbci_cyton_daisy_sd(path).rows


def normalize_openbci_sd_events(
    rows: Iterable[OpenBCICytonSDRow],
    *,
    transmission_attempt_by_frame_index: dict[int, int] | None = None,
) -> NormalizationResult:
    attempts = transmission_attempt_by_frame_index or {}
    observations = tuple(
        MarkerByteObservation(
            marker_byte=row.marker_byte,
            source_path=SourcePath.SD,
            source_position=row.frame_index,
            sd_sample_index=row.frame_index,
            transmission_attempt=attempts.get(row.frame_index),
        )
        for row in rows
        if row.marker_byte not in {None, 0}
    )
    return normalize_marker_observations(observations)


__all__ = [
    "OPENBCI_ADS1299_CANDIDATE_GAINS",
    "OPENBCI_ADS1299_GAIN",
    "OPENBCI_ADS1299_SCALE_UV",
    "OPENBCI_ADS1299_VREF_V",
    "OPENBCI_SD_SAMPLE_RATE_HZ",
    "OPENBCI_V312_STREAM_BOUNDARY_LABELS",
    "OpenBCICytonSDInspection",
    "OpenBCICytonSDRow",
    "OpenBCICytonSDStreamBoundaryStamp",
    "OpenBCICytonSDStretch",
    "OpenBCICytonSDTerminalPartial",
    "OpenBCICytonSDTerminalPartialStamp",
    "decode_cyton_daisy_sd_tokens",
    "inspect_openbci_cyton_daisy_sd",
    "normalize_openbci_sd_events",
    "SD_STRETCH_SPAN_ERROR",
    "parse_openbci_cyton_daisy_sd",
    "sd_unbroken_stretches",
    "select_run_fit_stretch",
    "trunc_half_counts",
]
