"""Firmware-faithful stock Cyton+Daisy v3.1.2 SD card file renderer.

Stock firmware v3.1.2 formats one HEX row per sample (``SD_Card_Stuff.ino``)
a two-HEX sample counter, sixteen six-HEX EEG words and, when AUX is present,
three four-HEX AUX words, comma separated and terminated by ``\\n``. The file is
preallocated as a whole number of 512-byte blocks and the firmware writes each
cache block only once it is full; ``closeSDfile`` does not flush the final
partial block. A real card file therefore always ends with whole blocks of row
text, the last row cut at the block boundary wherever it falls (inside the
counter, any EEG word, any AUX word, right after a comma, or just before the
``\\n``), then NUL bytes up to the preallocated size.

Evidence: every one of the twelve card files in
``data/sd_dropzone`` ends its non-NUL content on a 512-byte boundary with an
unterminated row; observed preallocated sizes are 11000 blocks (5,632,000 B)
and 261000 blocks (133,632,000 B).

This renderer reproduces that tail so synthetic physical-format fixtures and
harness files exercise the same terminal-partial rule as real cards. It does
not change the provisional emulator SD format written by
``emulators.openbci.SyntheticSDCardRecorder`` (a different, versioned
hardware-like CSV that the physical parser never reads).
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

V312_SD_BLOCK_BYTES = 512


def format_v312_cyton_daisy_row(
    counter: int,
    eeg_words: Sequence[int],
    aux_words: Sequence[int] | None = None,
) -> str:
    """Return one stock HEX row (with its ``\\n``) for raw integer words."""

    if len(eeg_words) != 16:
        raise ValueError("A Cyton+Daisy SD row carries exactly sixteen EEG words")
    if aux_words is not None and len(aux_words) != 3:
        raise ValueError("A Cyton+Daisy SD row carries zero or three AUX words")
    tokens = [f"{int(counter) & 0xFF:02X}"]
    tokens.extend(f"{int(value) & 0xFFFFFF:06X}" for value in eeg_words)
    if aux_words is not None:
        tokens.extend(f"{int(value) & 0xFFFF:04X}" for value in aux_words)
    return ",".join(tokens) + "\n"


def render_v312_sd_card_bytes(
    text: str | bytes,
    *,
    preallocated_blocks: int,
) -> bytes:
    """Persist ``text`` the way v3.1.2 closes a card file.

    Only whole 512-byte blocks of ``text`` are kept (the unflushed partial
    cache is lost, cutting the last row wherever the boundary falls) and the
    file is NUL-padded to ``preallocated_blocks`` blocks.
    """

    raw = text.encode("ascii") if isinstance(text, str) else bytes(text)
    if b"\x00" in raw:
        raise ValueError("SD row text must not contain NUL bytes")
    blocks = int(preallocated_blocks)
    persisted_length = len(raw) - (len(raw) % V312_SD_BLOCK_BYTES)
    size = blocks * V312_SD_BLOCK_BYTES
    if blocks <= 0 or size < persisted_length:
        raise ValueError(
            f"Preallocated size {size} B is smaller than the {persisted_length} B "
            "of whole blocks to persist"
        )
    return raw[:persisted_length] + b"\x00" * (size - persisted_length)


def write_v312_sd_card_file(
    path: str | Path,
    rows: Iterable[str],
    *,
    preallocated_blocks: int,
    header_lines: Iterable[str] = (),
) -> Path:
    """Write a firmware-faithful card file from header lines and row strings."""

    text = "".join(f"{line}\n" for line in header_lines) + "".join(rows)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(
        render_v312_sd_card_bytes(text, preallocated_blocks=preallocated_blocks)
    )
    return destination


__all__ = [
    "V312_SD_BLOCK_BYTES",
    "format_v312_cyton_daisy_row",
    "render_v312_sd_card_bytes",
    "write_v312_sd_card_file",
]
