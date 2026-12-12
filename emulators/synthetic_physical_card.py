"""Physical-format v3.1.2 card layout for the synthetic runtime.

The synthetic runtime used to hand the pipeline a provisional card: one
continuous count, no stream stamps, zero drift. That hid the 13f multi-stretch
failure. This module lays a Run's authoritative 250 Hz samples into a
card shaped like the real 13f file, so the synthetic campaign takes the same
path as real data: physical parser -> stretch selection -> slice
extraction.

Shape (all from the 13f card, ``OBCI_25.TXT``)

* the card is a series of unbroken stretches split by ``%STOP AT`` /
  ``%START AT`` stamps (board ``millis``); the sample counter restarts at 00
  in every stretch;
* short impedance stretches, with a few seconds of pause between them, come
  before and after the one long main stretch that holds the Run's slices;
* RUN_START sits in the first stretch and RUN_END in the last, both outside
  the main stretch (they are excluded from the fit and listed)
* the card runs fast against the authoritative (live-stream) samples by
  ``clock_drift_ppm`` -- what the 13f card fit against the live-stream stamps
  measured, which is about the live-row loss, not the board's clock against the
  host (pm258; the synthetic runtime sets the host side,
  ``eeg.testing.synthetic_runtime.emulated_authoritative_seconds_per_host_second``): the
  main stretch carries ``1 + ppm`` card rows per authoritative sample, and a
  marker byte lands on card row ``ceil(a * (1 + ppm))`` for authoritative
  index ``a``; each card row reads the authoritative sample at
  ``floor(row / (1 + ppm))`` (a repeated sample every ~1/ppm rows, which is
  what a faster ADC clock reading the same signal does);
* the file closes like v3.1.2: whole 512-byte blocks only, the
  last row cut at a block boundary, NUL padding to the preallocated size.

Edge region: the interpolation is not band-limited within ``_SINC_HALF_TAPS``
(80) rows of the first and last row of the main stretch, where tones of 30 Hz or
more can carry error up to about their own amplitude. The main stretch is the
Run's whole authoritative timeline; slices (2500 rows) start at condition
boundaries and the timeline carries a 250-row zero tail past the last marker, so
slices are not expected to reach those rows, but nothing in the layout enforces it.

The emulator does not model the stock stream-stop control; this is a layout
model of what the card file looks like, not a firmware emulation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from emulators.cyton_sd_v312_card import V312_SD_BLOCK_BYTES, render_v312_sd_card_bytes

ADS1299_SCALE_UV = (4.5 / 24 / ((2**23) - 1)) * 1_000_000.0  # = eeg.acquisition.openbci_sd
SD_NOMINAL_RATE_HZ = 250.0
_MAX_ADC = (2**23) - 1
_ROW = "%02X" + ",%06X" * 16
_ROW_NO_AUX = _ROW + "\n"
_ROW_AUX = _ROW + ",%04X,%04X,%04X\n"
_MARKER_LOCAL_ROW = 20  # RUN_START / RUN_END offset inside their own stretch
_MAX_RELOCATED_GAP_ROWS = 50
_BOARD_MILLIS_AT_FIRST_STRETCH = 60_000

# The 13f pauses (board seconds between stamps): the first and last are the
# longer stop -> start around the main Run, the ones between are impedance cycles.
_PRE_PAUSES_13F = (5.122, 7.143, 7.046, 7.102, 7.143, 7.098, 7.094, 7.094, 7.098,
                   7.094, 7.341, 7.046, 7.144, 7.044, 7.140, 7.044, 8.240)
_POST_PAUSES_13F = (5.167, 7.136, 7.245, 7.089, 7.291, 7.187, 6.993, 7.341, 7.187,
                    7.046, 7.098, 7.290, 7.090, 7.094, 7.094, 7.097, 8.236)


@dataclass(frozen=True)
class PhysicalCardModel:
    """How the synthetic card differs from one continuous count."""

    clock_drift_ppm: float = 171.0  # the 13f 96-anchor fit
    pre_pauses_s: tuple[float, ...] = _PRE_PAUSES_13F
    post_pauses_s: tuple[float, ...] = _POST_PAUSES_13F
    impedance_rows: int = 1282
    first_stretch_rows: int = 17_609
    last_stretch_rows: int = 906
    preallocated_slack_blocks: int = 4

    @property
    def rate_factor(self) -> float:
        return 1.0 + float(self.clock_drift_ppm) * 1e-6


DEFAULT_MODEL = PhysicalCardModel()


@dataclass(frozen=True)
class PhysicalCard:
    data: bytes
    main_stretch_index: int
    main_first_row: int
    main_rows: int
    stretch_rows: tuple[int, ...]
    clock_drift_ppm: float
    preallocated_blocks: int

    @property
    def stretch_count(self) -> int:
        return len(self.stretch_rows)


def main_row_for_authoritative_index(index: int, clock_drift_ppm: float) -> int:
    """Main-stretch row that carries authoritative sample ``index``'s marker."""

    return int(math.ceil(int(index) * (1.0 + float(clock_drift_ppm) * 1e-6)))


def _counts(values_uv: np.ndarray) -> np.ndarray:
    scaled = np.rint(np.asarray(values_uv, dtype="<f8") / ADS1299_SCALE_UV)
    return np.clip(scaled, -_MAX_ADC, _MAX_ADC).astype(np.int64)


_SINC_HALF_TAPS = 80
_SINC_BETA = 10.0
_SINC_CUTOFF = 1.0
_RESAMPLE_CHUNK_ROWS = 8192


def _resample_at(values_uv: np.ndarray, positions: np.ndarray) -> np.ndarray:
    """Band-limited value of ``(C, N)`` samples at fractional ``positions`` (samples).

    Kaiser-windowed sinc, ``2 * _SINC_HALF_TAPS`` taps, weights computed exactly
    per position (no phase table), normalised to unit DC gain. Cutoff is the
    full Nyquist band, 80 half-taps and beta 10: gain flat to about 1e-5
    (amplitude) up to 120 Hz at 250 Hz; the transition band begins above
    ~122 Hz, so 124 Hz is attenuated (the highest registered line is 120 Hz).
    Integer positions return the input sample exactly. Edges are extended by
    symmetric reflection, which is not band-limited: a tone of 30 Hz or more
    has error up to about its own amplitude within ``_SINC_HALF_TAPS`` rows of
    either end of the array passed in.
    """

    values = np.asarray(values_uv, dtype="<f8")
    channels, n = values.shape
    pad = _SINC_HALF_TAPS + 1
    padded = np.pad(values, ((0, 0), (pad, pad)), mode="symmetric")
    offsets = np.arange(-_SINC_HALF_TAPS + 1, _SINC_HALF_TAPS + 1)  # floor(p) + offset
    out = np.empty((channels, positions.size), dtype="<f8")
    for start in range(0, positions.size, _RESAMPLE_CHUNK_ROWS):
        pos = positions[start:start + _RESAMPLE_CHUNK_ROWS]
        base = np.floor(pos).astype(np.int64)
        dist = (base[:, None] + offsets[None, :]) - pos[:, None]  # sample - position
        window = np.i0(_SINC_BETA * np.sqrt(np.clip(1.0 - (dist / _SINC_HALF_TAPS) ** 2, 0.0, 1.0)))
        weights = _SINC_CUTOFF * np.sinc(_SINC_CUTOFF * dist) * window
        weights /= weights.sum(axis=1, keepdims=True)
        exact = pos == base  # integer position: the input sample itself (ppm 0 is an identity)
        if exact.any():
            weights[exact] = (offsets == 0).astype(float)
        index = np.clip(base[:, None] + offsets[None, :], -pad, n - 1 + pad) + pad
        for channel in range(channels):
            out[channel, start:start + pos.size] = np.einsum(
                "rk,rk->r", padded[channel][index], weights
            )
    return out


def _filler_row(channel_offset: int = 1000) -> list[int]:
    return [(channel_offset * (channel + 1)) & 0xFFFFFF for channel in range(16)]


def _write_rows(
    parts: list[str], rows: int, words_for_row, aux_for_row
) -> None:
    for local in range(rows):
        aux = aux_for_row(local)
        words = [word & 0xFFFFFF for word in words_for_row(local)]
        if aux is None:
            parts.append(_ROW_NO_AUX % (local & 0xFF, *words))
        else:
            parts.append(_ROW_AUX % (local & 0xFF, *words, *[a & 0xFFFF for a in aux]))


def build_physical_card(
    values_uv: np.ndarray,
    marker_bytes: np.ndarray,
    model: PhysicalCardModel = DEFAULT_MODEL,
    *,
    run_start_frame_count: int,
    run_end_frame_count: int,
) -> PhysicalCard:
    """Lay ``(16, N)`` authoritative samples and ``(N,)`` marker bytes on a card.

    The first ``run_start_frame_count`` non-zero marker bytes (every RUN_START
    copy) move to the first stretch and the last ``run_end_frame_count`` (every
    RUN_END copy) to the last stretch, keeping each frame's byte spacing; every
    other marker byte stays in the main stretch.
    """

    values = np.asarray(values_uv, dtype="<f8")
    markers = np.asarray(marker_bytes, dtype=np.int64)
    if values.ndim != 2 or values.shape[0] != 16 or markers.shape != (values.shape[1],):
        raise ValueError("values must be (16, N) and marker_bytes (N,)")
    n = int(values.shape[1])
    factor = model.rate_factor
    nonzero = [int(i) for i in np.flatnonzero(markers)]
    start_idx = nonzero[: int(run_start_frame_count)]
    end_idx = nonzero[len(nonzero) - int(run_end_frame_count):] if run_end_frame_count else []
    if set(start_idx) & set(end_idx):
        raise ValueError("RUN_START and RUN_END marker bytes overlap")
    moved = set(start_idx) | set(end_idx)

    main_rows = main_row_for_authoritative_index(n - 1, model.clock_drift_ppm) + 1
    main_marker_at: dict[int, int] = {}
    for index in nonzero:
        if index not in moved:
            main_marker_at[main_row_for_authoritative_index(index, model.clock_drift_ppm)] = int(markers[index])

    def relocate(indices: list[int], stretch_rows: int) -> dict[int, int]:
        # Keep each frame's own byte spacing; squeeze the long gaps between
        # retransmitted copies so every copy fits its (short) stretch.
        placed: dict[int, int] = {}
        row = _MARKER_LOCAL_ROW
        previous: int | None = None
        for i in indices:
            if previous is not None:
                row += min(i - previous, _MAX_RELOCATED_GAP_ROWS)
            if row >= stretch_rows:
                raise ValueError(
                    f"relocated marker byte needs row {row} but its stretch has {stretch_rows} rows"
                )
            placed[row] = int(markers[i])
            previous = i
        return placed

    first_markers = relocate(start_idx, model.first_stretch_rows)
    last_markers = relocate(end_idx, model.last_stretch_rows)

    rows_per_stretch = [
        *([model.first_stretch_rows] + [model.impedance_rows] * (len(model.pre_pauses_s) - 1)
          if model.pre_pauses_s else []),
        main_rows,
        *([model.impedance_rows] * (len(model.post_pauses_s) - 1) + [model.last_stretch_rows]
          if model.post_pauses_s else []),
    ]
    main_index = len(model.pre_pauses_s)
    pauses = [*model.pre_pauses_s, *model.post_pauses_s]
    sd_rate = SD_NOMINAL_RATE_HZ * factor

    parts: list[str] = []
    board_ms = float(_BOARD_MILLIS_AT_FIRST_STRETCH)
    previous_end_ms: float | None = None
    last_stretch = len(rows_per_stretch) - 1
    for number, rows in enumerate(rows_per_stretch):
        if number:
            board_ms = previous_end_ms + pauses[number - 1] * 1000.0
        stamp = f"{int(round(board_ms)) & 0xFFFFFFFF:08X}"
        if number == 0:
            parts.append(f"%STOP AT\n{stamp}\n")
        else:
            end_stamp = f"{int(round(previous_end_ms)) & 0xFFFFFFFF:08X}"
            parts.append(f"%START AT\n{end_stamp}\n%STOP AT\n{stamp}\n")
        previous_end_ms = board_ms + rows / sd_rate * 1000.0

        if number == main_index:
            drifted = _counts(
                _resample_at(values, np.arange(main_rows, dtype="<f8") / factor)
            )

            def words(local, _c=drifted):
                return _c[:, local].tolist()

            def aux(local, _m=main_marker_at):
                value = _m.get(local)
                return [value, 0, 0] if value is not None else (
                    [0, 0, 0] if local % 10 == 0 else None
                )
        else:
            def words(local):
                return _filler_row()

            marks = first_markers if number == 0 else (last_markers if number == last_stretch else {})

            def aux(local, _m=marks):
                value = _m.get(local)
                return [value, 0, 0] if value is not None else (
                    [0, 0, 0] if local % 10 == 0 else None
                )
        _write_rows(parts, rows, words, aux)

    def persisted_ends_on_row_boundary(text: str) -> bool:
        cut = len(text) - (len(text) % V312_SD_BLOCK_BYTES)
        return cut == 0 or text[cut - 1] == "\n"

    text = "".join(parts)
    spare = 0
    while persisted_ends_on_row_boundary(text):
        # A real card always has an unflushed tail row; make sure ours does.
        text += _ROW_AUX % (spare & 0xFF, *_filler_row(), 0, 0, 0)
        spare += 1
    blocks = len(text) // V312_SD_BLOCK_BYTES + int(model.preallocated_slack_blocks)
    data = render_v312_sd_card_bytes(text, preallocated_blocks=blocks)
    return PhysicalCard(
        data=data,
        main_stretch_index=main_index,
        main_first_row=sum(rows_per_stretch[:main_index]),
        main_rows=main_rows,
        stretch_rows=tuple(rows_per_stretch),
        clock_drift_ppm=float(model.clock_drift_ppm),
        preallocated_blocks=blocks,
    )


__all__ = [
    "DEFAULT_MODEL",
    "PhysicalCard",
    "PhysicalCardModel",
    "build_physical_card",
    "main_row_for_authoritative_index",
]
