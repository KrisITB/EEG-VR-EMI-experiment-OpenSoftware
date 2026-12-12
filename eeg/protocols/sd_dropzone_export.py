"""Identify a dropzone SD file by board filename + semantic markers, and
export its decoded per-channel data for analysis.

the SD rail is never available live on the real rig -- the card is read
only after physical retrieval, powered off, and its files are copied by
hand into ``data/sd_dropzone/``. This module never touches the emulator's
automatic SD transport; it only reads files a human already placed in the
dropzone, and never moves or copies them.

Matching never uses date, mtime or dropzone arrival order. A candidate is
accepted only when **both** hold:

1. its filename exactly (case-insensitively) equals the filename the board
   itself reported (``board_reported_filename`` in the session record, see
   ``eeg.protocols.sd_session_record`` for what counts -- operator- or
   config-typed names never do); and
2. decoding the file with the **one** decoder the run's recorded source
   selects (``sd_source_kind``: the physical stock parser for hardware
   runs, the provisional parser for emulator runs; an unspecified source is
   refused, never guessed) recovers the run's complete semantic marker
   sequence, ``matched_complete``, via the same checksum-valid signature
   matcher the formal Phase 7A1 dropzone path uses.

Outcomes are exactly one of:

* ``matched`` -- one candidate satisfies both; carries the evidence and,
  when exporting, the ``.npz`` path;
* ``no_match`` -- no candidate satisfies both;
* ``ambiguous`` -- more than one candidate would match; refused, never
  resolved by picking one;
* ``refused`` -- the session record or a filename-matched file cannot be
  used (``reason_code`` names why: unspecified source, no board-reported
  filename, unusable marker evidence, a decode error, a sample-rate
  disagreement, an unsafe run id, or ``card_file_full``: the file is full and
  unusable).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

import numpy as np

from eeg.acquisition.openbci_sd import (
    OPENBCI_ADS1299_GAIN,
    OPENBCI_SD_SAMPLE_RATE_HZ,
    inspect_openbci_cyton_daisy_sd,
)
from eeg.acquisition.semantic_markers import (
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
)
from eeg.contracts.canonical_json import file_sha256
from eeg.protocols.sd_card_full import inspect_card_file_full
from eeg.contracts.path_authority import PathAuthorityError, authorize_path
from eeg.phantom_impedance_policy import CHANNEL_POSITION_MAP
from emulators.provisional_sd import parse_provisional_sd_file
from emulators.run_signature_matching import (
    FrameType,
    HostRunMarkerManifest,
    RunMatchState,
    build_host_run_marker_manifest,
    match_sd_file_to_host_run,
)

from .sd_identity import IdentityMismatch, resolve_manifest_identity
from .sd_run_match import card_file_links
from .sd_session_record import build_sd_session_record

DECODED_SUBDIRECTORY = "_decoded"
DECODED_NPZ_SCHEMA = "sd_dropzone_decoded.v1"
SOURCE_PHYSICAL = "physical_openbci_cyton_daisy"
SOURCE_EMULATOR = "emulator_provisional"
# The formal matcher builds its manifests at protocol version 2 when the
# evidence does not say otherwise (``sd_dropzone.py``); the same default here.
_DEFAULT_PROTOCOL_VERSION = 2
_SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
CHANNEL_IDS = tuple(f"CH{index:02d}" for index in range(1, 17))
CHANNEL_LABELS = tuple(CHANNEL_POSITION_MAP[channel] for channel in CHANNEL_IDS)


class _Refusal(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _candidate_paths(dropzone_dir: Path) -> list[Path]:
    # Sorted only so the listing is stable; order never picks a winner.
    return [path for path in sorted(Path(dropzone_dir).iterdir()) if path.is_file()]


def _decode_candidate(path: Path, source_kind: str) -> dict[str, Any]:
    """Decode with exactly the one parser ``source_kind`` names.

    Raises the parser's own error; the caller reports it, never falls back.
    """

    if source_kind == SOURCE_PHYSICAL:
        inspection = inspect_openbci_cyton_daisy_sd(path)
        return {
            "rows": inspection.rows,
            "stream_boundary_stamps": inspection.stream_boundary_stamps,
            "terminal_partial": inspection.terminal_partial,
            "terminal_partial_stamp": inspection.terminal_partial_stamp,
        }
    if source_kind == SOURCE_EMULATOR:
        return {
            "rows": parse_provisional_sd_file(path),
            "stream_boundary_stamps": (),
            "terminal_partial": None,
            "terminal_partial_stamp": None,
        }
    raise ValueError(f"Unsupported SD source kind: {source_kind}")


def _manifest_from_session_record(session_record: dict) -> HostRunMarkerManifest:
    """Rebuild the run's marker manifest, with the formal matcher's checks.

    Each evidence event's ``attempt_key``/``run_id`` must agree with the
    run, and the identity derivation must be one the matcher supports.
    """

    if session_record.get("markers_evidence_error"):
        raise _Refusal("marker_evidence_unusable", str(session_record["markers_evidence_error"]))
    markers = session_record.get("markers_issued") or []
    if not markers:
        raise _Refusal("marker_evidence_unusable", "session record lists no issued markers")
    run_id = str(session_record["run_id"])
    record_attempt_key = session_record.get("attempt_key")
    try:
        event_ids = [int(m["semantic_event_id_uint32"]) for m in markers]
        frame_types = [FrameType[str(m["frame_type"])] for m in markers]
    except (KeyError, TypeError, ValueError) as exc:
        raise _Refusal("marker_evidence_unusable", f"malformed marker event: {exc}") from exc
    try:
        derivation, manifest_attempt_key, manifest_campaign_id = resolve_manifest_identity(
            run_id=run_id,
            record_attempt_key=record_attempt_key,
            record_campaign_id=session_record.get("campaign_id"),
            derivations={
                str(m.get("identity_derivation_version") or HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION)
                for m in markers
            },
            evidence_attempt_keys=[m.get("attempt_key") for m in markers],
            evidence_campaign_ids=[m.get("campaign_id") for m in markers],
            evidence_run_ids=[m.get("run_id") for m in markers],
        )
    except IdentityMismatch as mismatch:
        raise _Refusal(mismatch.code, mismatch.reason) from mismatch
    try:
        versions = {
            int(m["protocol_version"]) for m in markers if m.get("protocol_version") is not None
        }
    except (TypeError, ValueError) as exc:
        raise _Refusal("marker_evidence_unusable", f"malformed protocol version: {exc}") from exc
    if len(versions) > 1:
        raise _Refusal("marker_evidence_unusable", "marker events mix protocol versions")
    protocol_version = next(iter(versions), _DEFAULT_PROTOCOL_VERSION)
    try:
        return build_host_run_marker_manifest(
            run_id,
            attempt_key=manifest_attempt_key,
            campaign_id=manifest_campaign_id,
            identity_derivation_version=derivation,
            protocol_version=protocol_version,
            expected_event_ids=event_ids,
            expected_frame_sequence=frame_types,
        )
    except ValueError as exc:
        raise _Refusal("unsupported_identity_derivation", str(exc)) from exc


def _checked_sample_rate(session_record: dict) -> float:
    """The SD sample rate, checked against the run's recorded rate.

    Both decoders describe the stock 250 sps card format (the provisional
    emulator format models the same card). A run that recorded a different
    SD rate, or none, is refused rather than exported at an assumed rate.
    """

    recorded = session_record.get("sd_recorded_sample_rate_hz")
    if recorded is None:
        raise _Refusal("sample_rate_unrecorded", "run records no SD sample rate")
    try:
        recorded_value = float(recorded)
    except (TypeError, ValueError) as exc:
        raise _Refusal("sample_rate_unrecorded", f"recorded SD rate is not a number: {recorded!r}") from exc
    if recorded_value != OPENBCI_SD_SAMPLE_RATE_HZ:
        raise _Refusal(
            "sample_rate_mismatch",
            f"run recorded SD rate {recorded_value} Hz, file format is "
            f"{OPENBCI_SD_SAMPLE_RATE_HZ} Hz",
        )
    return OPENBCI_SD_SAMPLE_RATE_HZ


def _export_label(session_record: dict) -> str:
    parts = [str(session_record["run_id"])]
    attempt = session_record.get("attempt_id") or session_record.get("attempt_key")
    if attempt:
        parts.append(str(attempt))
    for part in parts:
        if not _SAFE_LABEL.fullmatch(part) or ".." in part:
            raise _Refusal("unsafe_run_id", f"run/attempt id {part!r} is not a safe file label")
    return "__".join(parts)


def _row_arrays(rows, source_kind: str) -> dict[str, np.ndarray]:
    count = len(rows)
    counter = np.empty(count, dtype=np.int16)
    continuity = np.full(count, -1, dtype=np.int8)
    line_numbers = np.full(count, -1, dtype=np.int64)
    marker = np.full(count, -1, dtype=np.int16)
    marker_present = np.zeros(count, dtype=bool)
    previous_frame: Optional[int] = None
    for index, row in enumerate(rows):
        if source_kind == SOURCE_PHYSICAL:
            counter[index] = row.board_sample_counter
            if row.continuous_from_previous is not None:
                continuity[index] = 1 if row.continuous_from_previous else 0
            line_numbers[index] = row.source_line_number
        else:
            counter[index] = row.package_counter
            if previous_frame is not None:
                continuity[index] = 1 if row.frame_index == previous_frame + 1 else 0
            previous_frame = row.frame_index
        byte = row.marker_byte
        if byte is not None:
            marker[index] = int(byte)
            marker_present[index] = True
    return {
        "board_sample_counter": counter,
        "continuous_from_previous": continuity,
        "source_line_number": line_numbers,
        "marker_byte": marker,
        "marker_present": marker_present,
    }


def _export_decoded_npz(
    dropzone_dir: Path,
    session_record: dict,
    candidate_path: Path,
    decoded: dict,
    *,
    source_kind: str,
    sample_rate_hz: float,
    source_sha256: str,
    match_state: str,
) -> Path:
    destination_dir = Path(dropzone_dir) / DECODED_SUBDIRECTORY
    destination = destination_dir / f"{_export_label(session_record)}__{candidate_path.stem}.npz"
    try:
        authorize_path(destination_dir, destination)
    except PathAuthorityError as exc:
        raise _Refusal("unsafe_run_id", str(exc)) from exc
    destination_dir.mkdir(parents=True, exist_ok=True)
    rows = decoded["rows"]
    stamps = decoded["stream_boundary_stamps"]
    partial = decoded["terminal_partial"]
    cut_stamp = decoded.get("terminal_partial_stamp")
    arrays = _row_arrays(rows, source_kind)
    np.savez(
        destination,
        schema=np.str_(DECODED_NPZ_SCHEMA),
        channels_uv=np.array([row.channel_values_uv for row in rows], dtype=np.float64).T,
        channel_ids=np.array(CHANNEL_IDS),
        channel_labels=np.array(CHANNEL_LABELS),
        units=np.str_("uV"),
        ads1299_gain=np.int64(OPENBCI_ADS1299_GAIN),
        sample_rate_hz=np.float64(sample_rate_hz),
        **arrays,
        stream_boundary_labels=np.array([stamp.label for stamp in stamps], dtype=str),
        stream_boundary_millis_u32=np.array([stamp.millis_u32 for stamp in stamps], dtype=np.int64),
        stream_boundary_line_number=np.array(
            [stamp.source_line_number for stamp in stamps], dtype=np.int64
        ),
        terminal_partial_present=np.bool_(partial is not None),
        terminal_partial_line_number=np.int64(partial.source_line_number if partial else -1),
        # A final stamp cut by the v3.1.2 close: evidence only, no millis value.
        terminal_partial_stamp_present=np.bool_(cut_stamp is not None),
        terminal_partial_stamp_line_number=np.int64(cut_stamp.source_line_number if cut_stamp else -1),
        terminal_partial_stamp_trimmed_byte_count=np.int64(cut_stamp.trimmed_byte_count if cut_stamp else 0),
        terminal_partial_stamp_trimmed_text=np.str_(cut_stamp.trimmed_text if cut_stamp else ""),
        run_id=np.str_(str(session_record["run_id"])),
        attempt_key=np.str_(str(session_record.get("attempt_key") or "")),
        match_state=np.str_(match_state),
        sd_source_kind=np.str_(source_kind),
        source_file=np.str_(candidate_path.name),
        source_sha256=np.str_(source_sha256),
    )
    return destination


def _refused(run_id, code: str, reason: str) -> dict:
    return {"outcome": "refused", "run_id": run_id, "reason_code": code, "reason": reason}


def match_dropzone_to_session(
    *,
    session_record: dict,
    dropzone_dir: Path,
    export: bool = True,
    accept_d103_loss: bool = False,
) -> dict:
    """Identify the dropzone file (if any) belonging to ``session_record``.

    Parameters
    ----------
    session_record : dict
        As returned by ``eeg.protocols.sd_session_record.build_sd_session_record``.
    dropzone_dir : Path
        Directory holding manually-copied SD files (``data/sd_dropzone`` by
        convention). Only its top-level files are candidates.
    export : bool
        When a unique match is found, write a ``.npz`` under
        ``<dropzone_dir>/_decoded/``.
    accept_d103_loss : bool
        False (default; Main's morning-after import): only ``matched_complete`` is accepted. True (technical
        validation, pm115): the Scan's own linking rule, :func:`eeg.protocols.sd_run_match.card_file_links`,
        so a file with at most 3 condition onsets lost (never the first or the last, Run end present) is
        ``matched`` too. Either way a file identified as this Run's but not accepted is reported as
        ``no_match`` with its ``sd_marker_loss`` (the D-103 assessment), never as a marker mismatch.

    Returns
    -------
    dict
        ``{"outcome": "matched"|"no_match"|"ambiguous"|"refused", ...}``.
    """

    run_id = session_record.get("run_id")
    if not run_id:
        return _refused(None, "run_identity_missing", "session record has no run_id")
    source_kind = str(session_record.get("sd_source_kind") or "source_unspecified")
    if source_kind not in {SOURCE_PHYSICAL, SOURCE_EMULATOR}:
        return _refused(
            run_id,
            "sd_source_unspecified",
            f"run's SD source kind {source_kind!r} does not select a decoder",
        )
    filename = session_record.get("board_reported_filename")
    if not filename:
        return _refused(
            run_id,
            "no_board_reported_filename",
            str(
                session_record.get("board_filename_refusal_reason")
                or "session record has no board-reported SD filename"
            ),
        )
    try:
        manifest = _manifest_from_session_record(session_record)
        sample_rate_hz = _checked_sample_rate(session_record)
        if export:
            _export_label(session_record)
    except _Refusal as refusal:
        return _refused(run_id, refusal.code, refusal.reason)

    dropzone_dir = Path(dropzone_dir)
    if not dropzone_dir.is_dir():
        return {"outcome": "no_match", "run_id": run_id, "expected_filename": filename}

    accepted: list[dict] = []
    marker_loss: list[dict] = []
    decode_errors: list[dict] = []
    full_files: list[dict] = []
    for path in _candidate_paths(dropzone_dir):
        if path.name.casefold() != str(filename).casefold():
            continue
        # a full card file is unusable; it is refused with its
        # own reason code, never decoded or matched.
        try:
            full = inspect_card_file_full(path)
        except OSError as exc:
            decode_errors.append({"filename": path.name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if full is not None:
            full_files.append(full.to_dict())
            continue
        try:
            decoded = _decode_candidate(path, source_kind)
            result = match_sd_file_to_host_run(path, (manifest,), parsed_rows=decoded["rows"])
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            decode_errors.append({"filename": path.name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if result.canonical_run_id != str(run_id):
            continue
        d103 = result.d103_record()
        links = (
            card_file_links(result.state, d103)
            if accept_d103_loss
            else result.state is RunMatchState.MATCHED_COMPLETE
        )
        if links:
            accepted.append(
                {
                    "path": path,
                    "decoded": decoded,
                    "match_state": result.state.value,
                    "matched_semantic_event_ids": list(result.matched_semantic_event_ids),
                    "d103": d103,
                }
            )
        elif result.state is RunMatchState.MATCHED_INCOMPLETE:
            marker_loss.append({"filename": path.name, **d103})

    if full_files:
        refusal = _refused(run_id, "card_file_full", full_files[0]["message"])
        refusal["card_file_full"] = full_files
        return refusal
    if decode_errors:
        refusal = _refused(
            run_id,
            "sd_decode_failed",
            f"a file named {filename!r} could not be decoded as {source_kind}",
        )
        refusal["decode_errors"] = decode_errors
        return refusal
    if not accepted:
        no_match = {"outcome": "no_match", "run_id": run_id, "expected_filename": filename}
        if marker_loss:
            # identified as this Run's file, but markers are lost (beyond the rule, or any loss for a
            # complete-only caller): say so, never "its markers do not identify this Run".
            no_match["sd_marker_loss"] = marker_loss[0]
        return no_match
    if len(accepted) > 1:
        return {
            "outcome": "ambiguous",
            "run_id": run_id,
            "reason": "More than one dropzone file matches both the board filename and the marker sequence.",
            "candidates": [
                {"filename": item["path"].name, "match_state": item["match_state"]}
                for item in accepted
            ],
        }

    winner = accepted[0]
    source_sha256 = file_sha256(winner["path"])
    cut_stamp = winner["decoded"].get("terminal_partial_stamp")
    evidence = {
        # A final stamp cut by the v3.1.2 close: the exact bytes set aside, never a board time.
        "terminal_partial_stamp": None
        if cut_stamp is None
        else {
            "source_line_number": cut_stamp.source_line_number,
            "label": cut_stamp.label,
            "observed_label_text": cut_stamp.observed_label_text,
            "observed_value_prefix": cut_stamp.observed_value_prefix,
            "trimmed_byte_count": cut_stamp.trimmed_byte_count,
            "trimmed_text": cut_stamp.trimmed_text,
            "board_time_recorded": False,
        },
        "filename_match": winner["path"].name,
        "filename_authority": session_record.get("board_filename_authority"),
        "marker_sequence_match_state": winner["match_state"],
        "matched_semantic_event_ids": winner["matched_semantic_event_ids"],
        "sd_marker_loss": winner["d103"],
        "sd_source_kind": source_kind,
        "source_sha256": source_sha256,
    }
    outcome = {
        "outcome": "matched",
        "run_id": run_id,
        "matched_path": str(winner["path"]),
        "evidence": evidence,
    }
    if export:
        try:
            outcome["decoded_npz_path"] = str(
                _export_decoded_npz(
                    dropzone_dir,
                    session_record,
                    winner["path"],
                    winner["decoded"],
                    source_kind=source_kind,
                    sample_rate_hz=sample_rate_hz,
                    source_sha256=source_sha256,
                    match_state=winner["match_state"],
                )
            )
        except _Refusal as refusal:
            return _refused(run_id, refusal.code, refusal.reason)
    return outcome


def match_dropzone_to_run(
    *,
    run_dir: Path,
    dropzone_dir: Path,
    export: bool = True,
    accept_d103_loss: bool = False,
) -> dict:
    """Build the session record fresh from the run's artifacts, then match."""

    session_record = build_sd_session_record(run_dir)
    return match_dropzone_to_session(
        session_record=session_record, dropzone_dir=dropzone_dir, export=export,
        accept_d103_loss=accept_d103_loss,
    )


__all__ = [
    "CHANNEL_IDS",
    "CHANNEL_LABELS",
    "DECODED_NPZ_SCHEMA",
    "DECODED_SUBDIRECTORY",
    "match_dropzone_to_run",
    "match_dropzone_to_session",
]
