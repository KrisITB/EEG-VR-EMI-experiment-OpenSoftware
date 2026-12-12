"""Attaches an SD card file (raw or already-parsed) into a run directory.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
``attach_sd_file_to_run`` is the shared entry point ``eeg.protocols.sd_ingest``,
``eeg.protocols.sd_dropzone`` and ``eeg.protocols.run_manager`` all call; it
in turn calls into ``eeg.protocols.sd_text_parse`` (raw-text decoding) and
``eeg.protocols.sd_analysis_csv`` (marker alignment).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from eeg.file_management import (
    FileManagementPolicyError,
    atomic_write_new_bytes,
    load_sd_upload_policy,
    validate_sd_filename,
)

from .sd_analysis_csv import create_sd_marked_analysis_csv
from .sd_card_full import reject_if_card_file_full
from .sd_filename_gate import check_board_filename
from .sd_text_parse import parse_sd_text_to_csv


def attach_sd_file_to_run(
    run_dir: Path, src_file: Path, *, provenance: str, offered_name: str | None = None
) -> dict:
    """
    Copies and processes an SD file into a specific run directory.

    Parameters
    ----------
    run_dir : Path
        The target run folder.
    src_file : Path
        The source file path.
    provenance : str
        The method by which the file was attached (e.g., 'dropzone_auto_match').

    Returns
    -------
    dict
        Attachment metadata including resulting file paths.
    """
    src = Path(src_file)
    # a full card file is unusable; refuse it (CardFileFullError
    # code ``card_file_full``) before anything is copied or parsed.
    reject_if_card_file_full(src)
    # the file name the board reported when it opened the file must match
    # (``sd_filename_mismatch`` / ``sd_board_filename_unavailable``).
    check_board_filename(run_dir, offered_name or src.name)
    sd_dir = run_dir / "sd_card"
    sd_dir.mkdir(parents=True, exist_ok=True)
    destination = sd_dir / src.name

    manifest_path = run_dir / "run_manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
        prior_transfer = (manifest.get("sd_card") or {}).get("transfer_status") or {}
        prior_raw = prior_transfer.get("raw_file")
        if prior_raw and (run_dir / str(prior_raw)).is_file():
            raise FileExistsError(
                f"Run already has an attached SD source: {prior_raw}"
            )
    
    # Avoid copying a file onto itself
    if src.resolve() != destination.resolve():
        atomic_write_new_bytes(destination, src.read_bytes())

    # Automatically parse raw HEX/TXT files if possible
    parsed_file = None
    if destination.suffix.lower() == ".txt":
        parsed_destination = sd_dir / "sd_card_eeg_250hz.csv"
        parsed_temporary = sd_dir / f".parsed-{uuid.uuid4().hex[:12]}.csv"
        try:
            parse_sd_text_to_csv(destination, parsed_temporary)
            atomic_write_new_bytes(
                parsed_destination,
                parsed_temporary.read_bytes(),
            )
        finally:
            parsed_temporary.unlink(missing_ok=True)
        parsed_file = parsed_destination
    elif destination.suffix.lower() == ".csv":
        parsed_file = destination

    # Extract sync markers to align epochs if available
    marked_file = None
    marker_alignment = None
    if parsed_file is not None:
        marked_result = create_sd_marked_analysis_csv(run_dir, parsed_file)
        marked_file = marked_result.get("path")
        marker_alignment = marked_result.get("alignment")

    return {
        "raw_file": destination.relative_to(run_dir).as_posix(),
        "parsed_file": parsed_file.relative_to(run_dir).as_posix() if parsed_file else None,
        "marked_file": marked_file.relative_to(run_dir).as_posix() if marked_file else None,
        "marker_alignment": marker_alignment,
        "size_bytes": destination.stat().st_size,
        "provenance": provenance,
    }


def _safe_sd_filename(filename: str) -> str:
    """
    Sanitizes and validates an incoming SD filename.

    Parameters
    ----------
    filename : str
        The original name.

    Returns
    -------
    str
        The cleaned filename.

    Raises
    ------
    ValueError
        If the filename is empty or has an unsupported suffix.
    """
    try:
        return validate_sd_filename(filename, load_sd_upload_policy())
    except FileManagementPolicyError as exc:
        raise ValueError(str(exc)) from exc


