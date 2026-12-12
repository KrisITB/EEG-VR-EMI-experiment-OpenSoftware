"""The system's own diagnosis of why a Run's SD card file is unusable (read-only).

The operator is not asked to know what went wrong: this works it out from what is already on disk and
reuses the existing refusal-to-reason mapping of :mod:`eeg.morning_after` (``_import_refusal`` and
``SD_BUTTON_REFUSAL_CODES``) and the labels of :data:`eeg.pair_rerecord.REASON_LABELS`. Nothing is written
or moved here. Beyond reading the small ``_rejected`` records, the one read is the checksum of the drop-zone
file a record names: a record counts only for the exact bytes it was written for, because the
board reuses card file names across nights.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from eeg import morning_after, pair_rerecord
from eeg.contracts.canonical_json import file_sha256

#: Where a problem was read from: a ``_rejected`` record the Scan wrote (a full card file), or the Scan's own
#: match of the Run against the drop zone (pm115: never "rejected" when nothing was rejected).
SOURCE = "rejected_record"
SCAN_SOURCE = "scan_result"

#: (path, size, mtime_ns) -> sha256, so a list of many Runs hashes each card file once.
_DIGEST_CACHE: dict[tuple, str] = {}
_DIGEST_CACHE_LIMIT = 256


def _digest(path: Path) -> Optional[str]:
    try:
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        cached = _DIGEST_CACHE.get(key)
        if cached is None:
            cached = file_sha256(path)
            if len(_DIGEST_CACHE) >= _DIGEST_CACHE_LIMIT:
                _DIGEST_CACHE.clear()
            _DIGEST_CACHE[key] = cached
        return cached
    except OSError:
        return None


def _bare(digest: object) -> str:
    return str(digest or "").strip().lower().removeprefix("sha256:")


def _rejected_full_record(dropzone_dir: Path, expected: Optional[str]) -> Optional[dict]:
    """The newest ``_rejected/<file>.<digest>.card_file_full.json`` for the Run's expected filename.

    matched by file name AND checksum. The record counts only while a top-level drop-zone file of that
    name holds exactly the bytes the record was written for (same size, same sha256). A record with no
    checksum, or whose file is gone or was replaced by another file of the same name, matches nothing.
    """

    dropzone = Path(dropzone_dir)
    directory = dropzone / "_rejected"
    if not expected or not directory.is_dir():
        return None
    wanted = str(expected).casefold()
    try:
        files = [p for p in dropzone.iterdir() if p.is_file() and p.name.casefold() == wanted]
    except OSError:
        return None
    if not files:
        return None
    best = None
    for path in sorted(directory.glob("*.card_file_full.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or str(record.get("filename") or "").casefold() != wanted:
            continue
        recorded = _bare(record.get("sha256"))
        if not recorded:
            continue  # cannot be verified against the file: fail closed
        size = record.get("size_bytes")
        for card in files:
            try:
                if size is not None and int(size) != card.stat().st_size:
                    continue
            except (OSError, TypeError, ValueError):
                continue
            if _bare(_digest(card)) == recorded:
                best = record
                break
    return best


def rejected_record_for(dropzone_dir: Path, expected: Optional[str]) -> Optional[dict]:
    """Public read-only lookup (the Run Data Library uses it for its SD label)."""

    return _rejected_full_record(dropzone_dir, expected)


def _full_evidence(record: dict) -> str:
    name = record.get("filename") or "The card file"
    offset = record.get("footer_byte_offset")
    size = record.get("size_bytes")
    if offset is not None:
        return (
            f"{name}: the board's end-of-file summary is present at byte {int(offset):,} "
            "(card file full, D-105)"
        )
    if size is not None:
        return f"{name}: the file reached the card's capacity ({int(size):,} bytes; card file full, D-105)"
    return f"{name}: the card file is full (D-105)"


def _problem(code: str, evidence: str, source: str = SCAN_SOURCE) -> dict:
    return {
        "reason_code": code,
        "label": pair_rerecord.REASON_LABELS.get(code, code),
        "evidence": evidence,
        "source": source,
    }


def compute_problem(match: Optional[dict], dropzone_dir: Path) -> Optional[dict]:
    """``{"reason_code","label","evidence","source"}`` or ``None`` when the system cannot tell."""

    match = match or {}
    if match.get("outcome") == "matched":
        return None  # the file imports; nothing is wrong
    expected = match.get("expected_filename")
    record = _rejected_full_record(Path(dropzone_dir), expected)
    if record is not None:
        return _problem("sd_file_full", _full_evidence(record), SOURCE)
    if match.get("reason_code") == "no_board_reported_filename":
        # The board never reported a card file name for this Run, so no card file can belong to it.
        return _problem("sd_file_missing", "The board never reported a card file name for this Run, so there is no card file to import.")
    refusal = morning_after._import_refusal(match, Path(dropzone_dir))
    code = morning_after.SD_BUTTON_REFUSAL_CODES.get(str(refusal.get("reason_code")))
    if not code:
        return None
    evidence = str(refusal.get("reason") or "")
    if code == "sd_file_full" and expected:
        evidence = f"{expected}: the card file is full (it carries the board's end-of-file summary or reached capacity)."
    return _problem(code, evidence)
