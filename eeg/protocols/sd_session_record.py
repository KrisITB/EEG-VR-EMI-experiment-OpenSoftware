"""Consolidated, read-only per-session SD record.

The production SD-session contract (``eeg.protocols.run_manager``,
``eeg.board.CytonBoardManager.prepare_physical_main_recording``) already
records every field this module reports durably. This module captures
nothing new from the board; it only reads those facts back into one small
file per run, ``derived/sd_session_record.v1.json``, so the dropzone matcher
(``eeg.protocols.sd_dropzone_export``) has one place to read.

Every read goes through the existing run-artifact authority,
``eeg.acquisition.run_artifacts.resolve_run_artifacts``. That authority
handles both layouts:

* the current/simple layout (Phase 7A1), where ``run_manifest.json`` is the
  provenance manifest (``scientific_identity``, ``operational_metadata``)
  and the runtime manifest -- ``sd_card``, ``files``, ``sources`` -- lives
  in the checksummed ``raw/host_events/protocol_runtime.json``; and
* the legacy flat layout, where ``run_manifest.json`` is itself the runtime
  manifest.

It also decides ``sd_source_kind`` (which SD decoder is authoritative for
this run) and refuses to guess it for a simple run that did not record its
source.

**Filename authority.** Only a filename the board itself reported counts:

* hardware source: the ``obci_filename`` from an acknowledged SD open -- the
  run's ``sd_card.open_state`` is ``acknowledged_open`` or
  ``closed_awaiting_sd``, the recorded start fence passed, its
  ``sd_open_acknowledgement_exact`` predicate is true, and its
  ``sd_open_filenames`` is exactly ``[expected_filename]``;
* emulator source: the path the emulated SD recorder itself reported
  (``sd_card.emulator``), which is the emulated board's equivalent.

Operator- or config-supplied names (``expected_sd_filename(s)`` in the run
config) are kept only as informational ``operator_expected_filename(s)`` and
never count as the board's filename.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from eeg.acquisition.io import atomic_write_json
from eeg.acquisition.run_artifacts import (
    read_runtime_manifest,
    resolve_run_artifacts,
    sd_source_kind_of,
)

SD_SESSION_RECORD_SCHEMA = "sd_session_record.v1"
SD_SESSION_RECORD_FILENAME = "sd_session_record.v1.json"
SD_SESSION_RECORD_RELATIVE_PATH = f"derived/{SD_SESSION_RECORD_FILENAME}"

FILENAME_AUTHORITY_BOARD_ACK = "board_sd_open_acknowledgement"
FILENAME_AUTHORITY_EMULATOR = "emulator_sd_recorder_path"

_ACKNOWLEDGED_OPEN_STATES = frozenset({"acknowledged_open", "closed_awaiting_sd"})


class SDSessionRecordError(ValueError):
    """The run's artifacts cannot yield a usable SD session record.

    ``code`` is a stable, named reason a route can return as a 4xx.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _load_markers_issued(evidence_path: Optional[Path]) -> tuple[list[dict], Optional[str]]:
    """Read the semantic-marker evidence JSONL.

    Returns ``(markers, error)``. A malformed evidence file is reported as
    an error string, never silently truncated: the matcher refuses on it.
    """

    if evidence_path is None:
        return [], "run records no semantic-marker evidence file"
    if not evidence_path.is_file():
        return [], "semantic-marker evidence file is missing"
    markers: list[dict] = []
    try:
        lines = evidence_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"semantic-marker evidence unreadable: {exc}"
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            return [], f"semantic-marker evidence line {line_number} is not JSON: {exc}"
        if not isinstance(event, dict):
            return [], f"semantic-marker evidence line {line_number} is not an object"
        markers.append(
            {
                "semantic_event_id_uint32": event.get("semantic_event_id_uint32"),
                "frame_type": event.get("frame_type"),
                "attempt_key": event.get("attempt_key"),
                "campaign_id": event.get("campaign_id"),
                "run_id": event.get("run_id"),
                "identity_derivation_version": event.get(
                    "semantic_identity_derivation_version"
                ),
                "protocol_version": event.get("semantic_marker_protocol_version"),
                "recorded_at": event.get("recorded_at") or event.get("host_time"),
            }
        )
    return markers, None


def _emulator_reported_names(sd_card: dict) -> set[str]:
    emulator = sd_card.get("emulator")
    if not isinstance(emulator, dict):
        return set()
    candidates = [
        emulator.get("path"),
        (emulator.get("sd_card") or {}).get("path")
        if isinstance(emulator.get("sd_card"), dict)
        else None,
        ((emulator.get("emulator") or {}).get("sd_card") or {}).get("path")
        if isinstance(emulator.get("emulator"), dict)
        else None,
    ]
    return {Path(str(value)).name for value in candidates if value}


def emulator_reported_names(sd_card: dict) -> set[str]:
    """File names the emulated SD recorder reported (public wrapper)."""

    return _emulator_reported_names(sd_card)


def board_acknowledged_filename(sd_card: dict, sd_source_kind: str) -> dict[str, Any]:
    """Return the board-reported SD filename, or why there is none.

    Returns ``{"filename", "authority", "refusal_reason", "sd_open_acknowledgement_exact"}``.
    ``filename`` is set only when it is backed by the board's own report.
    """

    expected = sd_card.get("expected_filename")
    fence = sd_card.get("start_fence_validation")
    evidence = fence.get("evidence") if isinstance(fence, dict) else None
    ack_exact = (
        evidence.get("sd_open_acknowledgement_exact") is True
        if isinstance(evidence, dict)
        else False
    )
    outcome: dict[str, Any] = {
        "filename": None,
        "authority": None,
        "refusal_reason": None,
        "sd_open_acknowledgement_exact": ack_exact,
    }
    if sd_source_kind == "physical_openbci_cyton_daisy":
        if sd_card.get("open_state") not in _ACKNOWLEDGED_OPEN_STATES:
            outcome["refusal_reason"] = (
                f"SD open_state {sd_card.get('open_state')!r} is not an acknowledged open"
            )
        elif not isinstance(fence, dict) or fence.get("passed") is not True:
            outcome["refusal_reason"] = "recorded SD start fence did not pass"
        elif not ack_exact:
            outcome["refusal_reason"] = "recorded SD-open acknowledgement is not exact"
        elif not expected or list(evidence.get("sd_open_filenames") or []) != [expected]:
            outcome["refusal_reason"] = (
                "acknowledged SD-open filename disagrees with the recorded filename"
            )
        else:
            outcome["filename"] = str(expected)
            outcome["authority"] = FILENAME_AUTHORITY_BOARD_ACK
        return outcome
    if sd_source_kind == "emulator_provisional":
        if expected and str(expected) in _emulator_reported_names(sd_card):
            outcome["filename"] = str(expected)
            outcome["authority"] = FILENAME_AUTHORITY_EMULATOR
        else:
            outcome["refusal_reason"] = "no emulator-reported SD recorder filename"
        return outcome
    outcome["refusal_reason"] = f"SD source kind {sd_source_kind!r} has no filename authority"
    return outcome


def _bare_file_name(value: Any) -> Optional[str]:
    name = str(value or "")
    return name if name not in {"", ".", ".."} and Path(name).name == name else None


def run_card_filename(run_dir: str | Path) -> Optional[str]:
    """This Run's card file name as the board reported it, or ``None``. Reads only.

    First the name saved at the SD close (``sd_card/transfer_status.json`` ->
    ``sd_stop.expected_filename``). That entry can be absent, and attaching a card
    file rewrites the status without it; then the Run manifest's
    ``sd_card.expected_filename``, only when the board's SD-open reply backs it
    (:func:`board_acknowledged_filename`, the authority the attach gate uses).
    Only this Run's own records are read: never the card, the drop zone or another Run.
    """

    run_dir = Path(run_dir)
    try:
        status = json.loads((run_dir / "sd_card" / "transfer_status.json").read_text(encoding="utf-8"))
        name = _bare_file_name(status["sd_stop"]["expected_filename"])
    except (OSError, KeyError, TypeError, ValueError):
        name = None
    if name is not None:
        return name
    try:
        runtime, provenance, _inventory = read_runtime_manifest(run_dir)
        sd_card = runtime["sd_card"]
        filename = board_acknowledged_filename(sd_card, sd_source_kind_of(runtime, provenance))
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return _bare_file_name(filename["filename"])


def build_sd_session_record(run_dir: Path) -> dict:
    """Build (without writing) the consolidated SD session record.

    Raises
    ------
    FileNotFoundError
        ``run_manifest.json`` (or, on a simple run, its runtime manifest) is
        absent.
    SDSessionRecordError
        The run's artifacts exist but cannot be resolved into a usable
        record (bad checksum, malformed JSON, missing identity).
    """

    run_dir = Path(run_dir)
    try:
        artifacts = resolve_run_artifacts(run_dir)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise SDSessionRecordError("run_artifacts_unresolvable", str(exc)) from exc

    runtime = artifacts.runtime_manifest
    provenance = artifacts.provenance_manifest
    if provenance is not None:
        identity = provenance.get("scientific_identity") or {}
        run_id = identity.get("run_id")
        attempt_key = identity.get("attempt_key")
        attempt_id = identity.get("attempt_id")
        scientific_purpose = identity.get("purpose")
        # the campaign id written into this attempt's own record at allocation.
        campaign_id = (provenance.get("operational_metadata") or {}).get("semantic_campaign_id")
        layout = "simple"
    else:
        identity = runtime.get("scientific_identity") or {}
        run_id = runtime.get("run_id")
        attempt_key = identity.get("attempt_key")
        attempt_id = identity.get("attempt_id")
        scientific_purpose = (runtime.get("provenance") or {}).get("scientific_purpose")
        campaign_id = (runtime.get("operational_metadata") or {}).get("semantic_campaign_id")
        layout = "legacy"
    if not run_id:
        raise SDSessionRecordError(
            "run_identity_missing", f"Run under {run_dir} records no run_id"
        )

    sd_card = runtime.get("sd_card") or {}
    if not isinstance(sd_card, dict):
        sd_card = {}
    sd_rate = ((runtime.get("sources") or {}).get("sd_card") or {}).get("sample_rate_hz")
    filename = board_acknowledged_filename(sd_card, artifacts.sd_source_kind)
    markers_issued, markers_error = _load_markers_issued(artifacts.semantic_evidence)
    evidence_rel = (
        artifacts.semantic_evidence.relative_to(artifacts.run_dir).as_posix()
        if artifacts.semantic_evidence is not None
        else None
    )

    return {
        "schema": SD_SESSION_RECORD_SCHEMA,
        "run_dir": str(artifacts.run_dir),
        "layout": layout,
        "run_id": str(run_id),
        "attempt_key": attempt_key,
        "campaign_id": campaign_id,
        "attempt_id": attempt_id,
        "hypothesis_name": runtime.get("hypothesis_name"),
        "scientific_purpose": scientific_purpose,
        "sd_source_kind": artifacts.sd_source_kind,
        "sd_recorded_sample_rate_hz": sd_rate,
        "connection_generation": sd_card.get("connection_generation"),
        "connection_identity": sd_card.get("connection_identity"),
        "sd_command": sd_card.get("command"),
        "board_reported_filename": filename["filename"],
        "board_filename_authority": filename["authority"],
        "board_filename_refusal_reason": filename["refusal_reason"],
        "sd_open_acknowledgement_exact": filename["sd_open_acknowledgement_exact"],
        "operator_expected_filename": sd_card.get("expected_filename"),
        "operator_expected_filenames": list(sd_card.get("expected_filenames") or []),
        "board_reply_text": sd_card.get("response"),
        "open_state": sd_card.get("open_state"),
        "sd_status": sd_card.get("status"),
        "host_start_time": runtime.get("started_at"),
        "host_stop_time": runtime.get("stopped_at"),
        "markers_issued": markers_issued,
        "markers_evidence_path": evidence_rel,
        "markers_evidence_error": markers_error,
    }


def write_sd_session_record(run_dir: Path) -> Path:
    """Build and durably write the record under ``derived/``.

    Idempotent: each call fully replaces the file, atomically.
    """

    run_dir = Path(run_dir)
    record = build_sd_session_record(run_dir)
    destination = run_dir / SD_SESSION_RECORD_RELATIVE_PATH
    atomic_write_json(destination, record)
    return destination


__all__ = [
    "FILENAME_AUTHORITY_BOARD_ACK",
    "FILENAME_AUTHORITY_EMULATOR",
    "SD_SESSION_RECORD_FILENAME",
    "SD_SESSION_RECORD_RELATIVE_PATH",
    "SD_SESSION_RECORD_SCHEMA",
    "SDSessionRecordError",
    "board_acknowledged_filename",
    "build_sd_session_record",
    "run_card_filename",
    "write_sd_session_record",
]
