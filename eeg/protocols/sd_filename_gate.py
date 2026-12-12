"""the file name the board reported when it opened the file must match.

(operator) "a card file is bound to its campaign, Run and
attempt by the identity fingerprint in its Run-start and Run-end markers,
which is made from all three and must match what the computer sent; the file
name the board reported when it opened the file must also match."

The board-reported name is the one ``eeg.protocols.sd_session_record``
already resolves (``Corresponding SD file OBCI_XX.TXT`` acknowledged at the
SD open; operator- or config-typed names never count). This gate sits in the
same refusal path as the full-file check (every attach path) and has
its own reason codes:

* ``sd_filename_mismatch``: the Run recorded a board-reported name and the
  offered file has another (compared case-insensitively, like the matcher);
* ``sd_board_filename_unavailable``: a real-board Run (any derivation, the 24
  Runs already recorded included) has no board-reported name on record, so the
  name cannot be checked and nothing is attached. Only a layout that records no
  session evidence at all, or an emulated Run whose harness records no
  emulated-board name, is not blocked for lack of a name. A recorded name is
  always enforced.

**Recorded Runs:** the gate applies to
the 24 recorded Runs when a file is attached to them. Already-attached records
are not re-checked or changed.

The file checksum plays no part here (it only finds exact duplicates and
files already attached).
"""

from __future__ import annotations

import logging
from pathlib import Path


from eeg.acquisition.run_artifacts import resolve_run_artifacts

from .sd_session_record import (
    SDSessionRecordError,
    build_sd_session_record,
    emulator_reported_names,
)

logger = logging.getLogger(__name__)

SD_FILENAME_MISMATCH_CODE = "sd_filename_mismatch"
SD_BOARD_FILENAME_UNAVAILABLE_CODE = "sd_board_filename_unavailable"
SD_FILENAME_GATE_DECISIONS = ("D-106",)


class SDFilenameGateError(ValueError):
    """A file was offered to a Run whose board-reported name it does not carry."""

    def __init__(self, code: str, message: str, *, expected: str | None, offered: str) -> None:
        super().__init__(message)
        self.code = code
        self.expected_filename = expected
        self.offered_filename = offered

    def to_dict(self) -> dict:
        return {
            "reason_code": self.code,
            "expected_filename": self.expected_filename,
            "offered_filename": self.offered_filename,
            "decisions": list(SD_FILENAME_GATE_DECISIONS),
            "message": str(self),
        }


def sd_filename_gate_response(error: SDFilenameGateError) -> dict:
    """The 409 body a route returns for a file-name refusal."""

    return {"error": str(error), "reason_code": error.code, "sd_filename_gate": error.to_dict()}


def _emulator_run_name(run_dir: str | Path) -> tuple[bool, str | None]:
    """``(is_not_a_real_board_run, name the emulated board reported, if any)``.

    An emulated Run that writes the physical v3.1.2 card layout is decoded as
    physical, which makes the session record look for a hardware
    SD-open acknowledgement an emulator never sends. The emulator's own recorder
    path IS the emulated board's report, so for an emulator-sourced Run that is
    the name that counts. Real hardware never takes this branch.
    """

    try:
        artifacts = resolve_run_artifacts(Path(run_dir))
    except (OSError, ValueError, FileNotFoundError):
        return False, None
    runtime = artifacts.runtime_manifest or {}
    lsl_source = str(((runtime.get("sources") or {}).get("lsl") or {}).get("source") or "")
    if lsl_source != "emulator":
        # ``hardware`` is the only source a real board reports (CytonBoardManager.source_mode).
        # A legacy-layout fixture with some other source is not a real-board Run;
        # a current-layout Run (provenance manifest) is held to the name.
        return lsl_source != "hardware" and artifacts.provenance_manifest is None, None
    sd_card = runtime.get("sd_card") or {}
    expected = sd_card.get("expected_filename") if isinstance(sd_card, dict) else None
    if expected and str(expected) in emulator_reported_names(sd_card):
        return True, str(expected)
    return True, None


def check_board_filename(run_dir: str | Path, offered_name: str) -> None:
    """Raise :class:`SDFilenameGateError` unless ``offered_name`` is the board's name."""

    offered = Path(str(offered_name)).name
    try:
        record = build_sd_session_record(Path(run_dir))
    except FileNotFoundError:
        # The Run has no record at all (nothing was ever written for it): there is
        # no name to enforce here; the fingerprint is the binding.
        return
    except (SDSessionRecordError, OSError, ValueError) as exc:
        # A record exists but cannot be read: the name cannot be checked, so
        # nothing is attached (never a quiet pass).
        message = (
            f"{SD_BOARD_FILENAME_UNAVAILABLE_CODE}: this Run's record cannot be read "
            f"({exc}), so {offered} cannot be checked against the board's file name (D-106)"
        )
        logger.error("%s", message)
        raise SDFilenameGateError(
            SD_BOARD_FILENAME_UNAVAILABLE_CODE, message, expected=None, offered=offered
        ) from exc
    emulator_run, emulator_name = _emulator_run_name(run_dir)
    expected = record.get("board_reported_filename") or emulator_name
    if not expected:
        # No name on record. A Run that is not from a real board (EMULATED, or a
        # fixture whose source is not "hardware") whose synthetic harness records no
        # emulated-board name cannot be checked (the markers bind it). A real-board
        # Run of ANY derivation, the 24 recorded Runs included, must have the name
        # the board reported: a missing name never lets a file pass.
        if emulator_run or record.get("sd_source_kind") == "emulator_provisional":
            return
        message = (
            f"{SD_BOARD_FILENAME_UNAVAILABLE_CODE}: this Run records no file name "
            f"reported by the board ({record.get('board_filename_refusal_reason')}), so "
            f"{offered} cannot be checked against it (D-106)"
        )
        logger.error("%s", message)
        raise SDFilenameGateError(
            SD_BOARD_FILENAME_UNAVAILABLE_CODE, message, expected=None, offered=offered
        )
    if offered.casefold() != str(expected).casefold():
        message = (
            f"{SD_FILENAME_MISMATCH_CODE}: the board named this Run's card file "
            f"{expected} when it opened it; {offered} is not that file (D-106)"
        )
        logger.error("%s", message)
        raise SDFilenameGateError(
            SD_FILENAME_MISMATCH_CODE, message, expected=str(expected), offered=offered
        )


__all__ = [
    "SDFilenameGateError",
    "SD_BOARD_FILENAME_UNAVAILABLE_CODE",
    "SD_FILENAME_GATE_DECISIONS",
    "SD_FILENAME_MISMATCH_CODE",
    "check_board_filename",
    "sd_filename_gate_response",
]
