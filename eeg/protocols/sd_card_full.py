"""(OBCI_58 defect C) a FULL card file is unusable and is rejected.

(operator, recorded) "A card file that is full (it reached its capacity or carries the
board's end-of-file summary) is rejected. There is no separate check of the
file's length against the Run.": such a file is treated as unusable
and its pair is re-recorded (the re-record control is a later package; this
module only detects and refuses).

Two independent signs, each read from facts this project already holds. No
new number is introduced here.

(a) ``capacity_reached``. Every card file is preallocated to its preset's
    whole number of 512-byte blocks (``sd_span.FIRMWARE_BLOCKS`` x
    ``sd_span.BLOCK_BYTES``, read from OpenBCI_Cyton_Library v3.1.2), so the
    file SIZE says nothing: every ``H`` file is 133,632,000 B. What differs is
    how much of it was written. A ``j`` close keeps only the completed blocks,
    so the written (non-NUL) content of a normal file ends on a block boundary
    well short of the end (a technical-validation Run uses about 55% of the
    ``H`` file); when the file fills, the firmware writes every block itself,
    so written content reaches into the LAST allocated block. That is the
    capacity test: the file is exactly a stock preset's allocation AND its
    written content is past ``allocation - BLOCK_BYTES``. (A row-count test
    alone would miss OBCI_58: its 1,027,934 rows are 4 short of
    ``allocation // MEASURED_BYTES_PER_LINE`` = 1,027,938 because the start
    stamp and the footer occupy the last bytes -- SD_DROPZONE_LEFTOVERS.md:44.)
(b) ``firmware_footer``. The board's end-of-file summary, a line that starts
    with ``%Total time mS:`` (the line before which OBCI_58's own parse failed,
    line 1,027,937). It is looked for anywhere in the file, as its own sign.
"""

from __future__ import annotations

import io
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .sd_span import BLOCK_BYTES, FIRMWARE_BLOCKS

logger = logging.getLogger(__name__)

CARD_FILE_FULL_REASON_CODE = "card_file_full"
FIRMWARE_FOOTER_LABEL = b"%Total time mS:"
CARD_FILE_FULL_DECISIONS = ("D-105", "D-104(9)")
SIGN_CAPACITY_REACHED = "capacity_reached"
SIGN_FIRMWARE_FOOTER = "firmware_footer"

_SCAN_CHUNK_BYTES = 8 * 1024 * 1024  # read size only; not a limit on anything


@dataclass(frozen=True)
class CardFileFullFinding:
    """Why a card file is full, with the evidence each sign rests on."""

    path: str
    size_bytes: int
    content_bytes: int
    signs: tuple[str, ...]
    preset: Optional[str] = None
    allocated_blocks: Optional[int] = None
    footer_byte_offset: Optional[int] = None
    reason_code: str = CARD_FILE_FULL_REASON_CODE
    decisions: tuple[str, ...] = field(default=CARD_FILE_FULL_DECISIONS)

    def message(self) -> str:
        parts = []
        if SIGN_CAPACITY_REACHED in self.signs:
            parts.append(
                f"written content ({self.content_bytes} B) reaches the last block of the "
                f"{self.preset!r} preset's {self.allocated_blocks}-block allocation"
            )
        if SIGN_FIRMWARE_FOOTER in self.signs:
            parts.append(
                f"the board's end-of-file summary ({FIRMWARE_FOOTER_LABEL.decode()}) is present "
                f"at byte {self.footer_byte_offset}"
            )
        return (
            f"{self.reason_code}: card file {Path(self.path).name} is full and unusable "
            f"(D-105, D-104 item 9): " + "; ".join(parts) + ". Its pair must be re-recorded."
        )

    def to_dict(self) -> dict:
        return {
            "reason_code": self.reason_code,
            "signs": list(self.signs),
            "path": self.path,
            "filename": Path(self.path).name,
            "size_bytes": self.size_bytes,
            "content_bytes": self.content_bytes,
            "preset": self.preset,
            "allocated_blocks": self.allocated_blocks,
            "footer_byte_offset": self.footer_byte_offset,
            "decisions": list(self.decisions),
            "message": self.message(),
        }


class CardFileFullError(ValueError):
    """A full card file was offered for attachment; carries ``code`` and the finding."""

    code = CARD_FILE_FULL_REASON_CODE

    def __init__(self, finding: CardFileFullFinding) -> None:
        self.finding = finding
        super().__init__(finding.message())


def _preset_for_allocation(size_bytes: int) -> Optional[str]:
    for preset, blocks in FIRMWARE_BLOCKS.items():
        if blocks * BLOCK_BYTES == size_bytes:
            return preset
    return None


def _written_content_bytes(handle, size_bytes: int) -> int:
    """Offset just past the last non-NUL byte (the data end the parser also uses)."""

    end = size_bytes
    while end > 0:
        start = max(0, end - _SCAN_CHUNK_BYTES)
        handle.seek(start)
        chunk = handle.read(end - start)
        stripped = chunk.rstrip(b"\x00")
        if stripped:
            return start + len(stripped)
        end = start
    return 0


def _footer_offset(handle, content_bytes: int) -> Optional[int]:
    """Byte offset of a line that starts with the footer label, else None."""

    label = FIRMWARE_FOOTER_LABEL
    # Each window repeats the previous window's last len(label) bytes, so a
    # label cut by a chunk boundary is still found, with the byte before it.
    overlap = len(label)
    handle.seek(0)
    position = 0
    tail = b""
    while position < content_bytes:
        chunk = handle.read(min(_SCAN_CHUNK_BYTES, content_bytes - position))
        if not chunk:
            break
        window = tail + chunk
        base = position - len(tail)
        index = window.find(label, 1 if tail else 0)
        while index >= 0:
            absolute = base + index
            if absolute == 0 or window[index - 1:index] in (b"\n", b"\r"):
                return absolute
            index = window.find(label, index + 1)
        tail = window[-overlap:]
        position += len(chunk)
    return None


def inspect_card_file_full(path: str | Path) -> Optional[CardFileFullFinding]:
    """Return why ``path`` is a full card file, or ``None`` if it is not full."""

    source = Path(path)
    size_bytes = os.stat(source).st_size
    with source.open("rb") as handle:
        return _inspect_handle(handle, size_bytes, str(source))


def inspect_card_file_full_bytes(content: bytes, *, name: str) -> Optional[CardFileFullFinding]:
    """The same test on an upload's bytes, before anything is written."""

    data = bytes(content)
    return _inspect_handle(io.BytesIO(data), len(data), str(name))


def _inspect_handle(handle, size_bytes: int, path_label: str) -> Optional[CardFileFullFinding]:
    content_bytes = _written_content_bytes(handle, size_bytes)
    footer_at = _footer_offset(handle, content_bytes)
    preset = _preset_for_allocation(size_bytes)
    signs: list[str] = []
    if preset is not None and content_bytes > size_bytes - BLOCK_BYTES:
        signs.append(SIGN_CAPACITY_REACHED)
    if footer_at is not None:
        signs.append(SIGN_FIRMWARE_FOOTER)
    if not signs:
        return None
    return CardFileFullFinding(
        path=path_label,
        size_bytes=size_bytes,
        content_bytes=content_bytes,
        signs=tuple(signs),
        preset=preset,
        allocated_blocks=FIRMWARE_BLOCKS[preset] if preset is not None else None,
        footer_byte_offset=footer_at,
    )


def card_file_full_response(error: CardFileFullError) -> dict:
    """The 409 body an upload route returns for a full card file."""

    return {
        "error": str(error),
        "reason_code": error.code,
        "card_file_full": error.finding.to_dict(),
    }


def reject_if_card_file_full(path: str | Path) -> None:
    """Raise ``CardFileFullError`` (logged at ERROR) when ``path`` is a full card file."""

    finding = inspect_card_file_full(path)
    if finding is None:
        return
    logger.error("%s", finding.message())
    raise CardFileFullError(finding)


__all__ = [
    "CARD_FILE_FULL_DECISIONS",
    "CARD_FILE_FULL_REASON_CODE",
    "CardFileFullError",
    "CardFileFullFinding",
    "FIRMWARE_FOOTER_LABEL",
    "SIGN_CAPACITY_REACHED",
    "SIGN_FIRMWARE_FOOTER",
    "inspect_card_file_full",
    "inspect_card_file_full_bytes",
    "card_file_full_response",
    "reject_if_card_file_full",
]
