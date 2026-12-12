"""``SDDropzoneCandidate`` and ``SDDropzoneService`` -- matches manually
dropped SD card files to protocol run folders.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed. Not
split further: ``SDDropzoneService`` is one class, and a class body is not
divided across files any more than a function's is.

``_finalize_attachment`` calls ``ProtocolRunManager._update_manifest_file``
directly (a forward reference in the original single file, resolved at call
time by Python's normal late name binding within a function body -- the
same reason ``run_manager.py`` itself reads certain names from other
submodules only inside method bodies). This module therefore imports
``eeg.protocols.run_manager`` directly; ``run_manager.py`` does not import
anything from this module, so the dependency is one-directional and there
is no import cycle.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
import time as _time

from eeg.acquisition.openbci_sd import parse_openbci_cyton_daisy_sd
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.acquisition.semantic_markers import (
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
)
from eeg.aliasing_sequence import ALIASING_HYPOTHESIS
from eeg.contracts.canonical_json import file_sha256
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from eeg.file_management import atomic_write_new_bytes
from eeg.research_provenance import FINAL_DISPOSITIONS, ResearchProvenanceError, is_simple_run_manifest, parse_attempt_id
from emulators.provisional_sd import parse_provisional_sd_file
from emulators.run_signature_matching import (
    FrameType,
    RunMatchState,
    build_host_run_marker_manifest,
    match_sd_file_to_host_run,
)

from .manifest_utils import _now, _parse_datetime
from .run_manager import ProtocolRunManager
from .sd_attach import _safe_sd_filename, attach_sd_file_to_run
from .sd_campaign_closure import ACTION as ENDED_CAMPAIGN_ACTION
from .sd_campaign_closure import CampaignClosedError, CampaignClosure, CampaignClosureReader, attempt_purpose
from .sd_card_full import CardFileFullError, CardFileFullFinding, inspect_card_file_full
from .sd_filename_gate import SDFilenameGateError, check_board_filename
from .sd_run_match import SD_MARKERS_BEYOND_D103_CODE, SDMarkerLossError, card_file_links
from .sd_identity import IdentityMismatch, resolve_manifest_identity
from .sd_ingest import SDIngestService
from .sd_text_parse import _inspect_sd_rows

DUPLICATE_DELETION_LOG_NAME = "sd_duplicate_deletions.jsonl"
# One lock for the verify -> log -> unlink sequence: crossed requests can never delete both copies.
_DUPLICATE_DELETE_LOCK = threading.Lock()

logger = logging.getLogger("eeg-vr-emi.protocols")

#: Audit B row m9 (pm144): the identity an automatic drop-zone match records on the import
#: (``sd_import:<identity>:...``), named for the Run's own purpose. Earlier records keep the
#: label they were written with; only new imports use these.
_AUTOMATIC_IMPORT_IDENTITY = {
    "MAIN_EXPERIMENT": "main-automatic-dropzone-match",
    "TECHNICAL_VALIDATION": "technical-validation-automatic-dropzone-match",
}
_PIPELINE_TEST_AUTOMATIC_IMPORT_IDENTITY = "pipeline-test-automatic-handoff"


def automatic_import_identity(run_dir: str | Path) -> str:
    """The automatic drop-zone import identity for the Run in ``run_dir`` (read from its own
    ``run_manifest.json``); a pipeline-test or unreadable record keeps the pipeline-test label."""

    try:
        record = json.loads((Path(run_dir) / "run_manifest.json").read_text(encoding="utf-8"))
        purpose = (record.get("scientific_identity") or {}).get("purpose")
    except (OSError, ValueError, AttributeError):
        purpose = None
    return _AUTOMATIC_IMPORT_IDENTITY.get(str(purpose), _PIPELINE_TEST_AUTOMATIC_IMPORT_IDENTITY)


def run_record_paths(data_dir: str | Path) -> set[Path]:
    """Every Run record file the drop-folder matcher reads, unfiltered (one definition; the
    card file name prediction ``eeg.card_file_counter`` reads the same set). Compatibility
    Runs (``<hypothesis>/<run_id>/run_manifest.json``, also the 25-second timing check and the
    10-minute recording), Phase 7A1 attempts, and the simple layout's runtime records under
    ``experiment1/`` (Main and technical validation, with or without a context folder)."""

    data_dir = Path(data_dir)
    return {
        *data_dir.glob("*/*/run_manifest.json"),
        *data_dir.glob(
            "acquisition/experiment1.v1/*/run-*/attempts/*/run_manifest.json"
        ),
        *data_dir.glob(
            "experiment1/*/run_*/attempt_*/raw/host_events/protocol_runtime.json"
        ),
        *data_dir.glob(
            "experiment1/*/*/run_*/attempt_*/raw/host_events/protocol_runtime.json"
        ),
    }



@dataclass(frozen=True)
class SDDropzoneCandidate:
    """
    Metadata representation of an unassigned SD card file found in the dropzone.

    Parameters
    ----------
    path: Path
        The absolute path to the candidate file.
    filename: str
        The base name of the candidate file.
    size_bytes: int
        The file size in bytes.
    modified_at: str
        The ISO-8601 modification timestamp.
    sample_rate_hz: float or None
        The estimated sample rate based on file contents, if applicable.
    duration_s: float or None
        The estimated recording duration in seconds.
    row_count: int
        The number of data rows in the file.
    supported: bool
        True if the file format is recognized and can be processed.
    reason: str, optional
        A message detailing why the file is unsupported, if applicable.
    reason_code: str, optional
        A stable code for why the file is unusable (``card_file_full``).
    card_file_full: CardFileFullFinding, optional
        The evidence for a full card file, when that is the reason.
    """
    path: Path
    filename: str
    size_bytes: int
    modified_at: str
    sample_rate_hz: Optional[float]
    duration_s: Optional[float]
    row_count: int
    supported: bool
    reason: Optional[str] = None
    reason_code: Optional[str] = None
    card_file_full: Optional[CardFileFullFinding] = None
    rejection_record: Optional[str] = None

    def to_dict(self) -> dict:
        """
        Converts the candidate instance into a dictionary.

        Returns
        -------
        dict
            A dictionary containing the properties of the candidate.
        """
        return {
            "filename": self.filename,
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "modified_at": self.modified_at,
            "sample_rate_hz": self.sample_rate_hz,
            "duration_s": self.duration_s,
            "row_count": self.row_count,
            "supported": self.supported,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "card_file_full": (
                self.card_file_full.to_dict() if self.card_file_full is not None else None
            ),
            "rejection_record": self.rejection_record,
        }
class SDScanProgress:
    """Tiny thread-safe in-memory progress record for the SD scan, and its one slot.

    Updated per file by every recording scan (never by ``preview``); read cheaply by the
    status route.  Reads take a short lock held only for a dict copy, so they
    never wait on the scan's file reads. ``try_begin`` takes the slot, ``finish``
    releases it: one recording scan at a time per drop folder
    (:meth:`SDDropzoneService.progress_for`).
    """

    def __init__(self, clock: Callable[[], float] = _time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._state = {
            "running": False, "started_at": None, "current_index": 0,
            "total": 0, "current_name": None, "finished_at": None,
        }
        self._t0: Optional[float] = None
        self._t1: Optional[float] = None

    def begin(self, total: int) -> None:
        with self._lock:
            self._t0, self._t1 = self._clock(), None
            self._state.update(
                running=True, started_at=self._t0, current_index=0,
                total=int(total), current_name=None, finished_at=None,
            )

    def try_begin(self, total: int, *, wait_s: float = 0.0) -> bool:
        """Begin only if no scan is running (check and begin under one lock), after
        waiting up to ``wait_s`` seconds for the running one to finish."""

        with self._lock:
            if not self._idle.wait_for(lambda: not self._state.get("running"), timeout=max(0.0, wait_s)):
                return False
            self._t0, self._t1 = self._clock(), None
            self._state.update(
                running=True, started_at=self._t0, current_index=0,
                total=int(total), current_name=None, finished_at=None,
            )
            return True

    def update(self, index: int, name: str) -> None:
        with self._lock:
            self._state.update(current_index=int(index), current_name=name)

    def finish(self) -> None:
        with self._lock:
            self._t1 = self._clock()
            self._state.update(running=False, finished_at=self._t1)
            self._idle.notify_all()

    def snapshot(self) -> dict:
        with self._lock:
            out = dict(self._state)
            if self._t0 is not None:
                out["elapsed_s"] = round((self._t1 if self._t1 is not None else self._clock()) - self._t0, 3)
            else:
                out["elapsed_s"] = None
            return out


class SDScanRunning(RuntimeError):
    """Another SD scan is running, so this one did not start. ``uploaded_file``: the
    drop-zone name of a file that was saved but not inspected, else None."""

    def __init__(self, message: str, *, uploaded_file: Optional[str] = None) -> None:
        super().__init__(message)
        self.uploaded_file = uploaded_file


class SDDropzoneService:
    """
    Matches manually dropped SD files to protocol run folders.

    This service scans a 'dropzone' directory for files copied from the
    hardware SD card, ranks them against active run manifests based on
    duration, timestamp, and configuration, and attaches them to the 
    corresponding run if a confident match is found.
    """

    #: One scan slot and progress record per resolved drop-zone folder.
    _slots: dict[str, SDScanProgress] = {}
    _slots_lock = threading.Lock()

    SUPPORTED_SUFFIXES = {".txt", ".csv"}

    #: How long a caller that must not fail (a file just added, the synthetic handoff,
    #: the listing after a manual attach or deletion) waits for a running scan.
    scan_wait_s = 900.0

    def __init__(
        self,
        *,
        data_dir: Path = Path("data"),
        dropzone_dir: Optional[Path] = None,
        min_attach_score: float = 55.0,
        ambiguity_margin: float = 6.0,
    ) -> None:
        """
        Initializes the SD dropzone service.

        Parameters
        ----------
        data_dir : Path, optional
            The base directory containing protocol run folders, by default Path("data").
        dropzone_dir : Path, optional
            The directory to scan for uploaded SD files. Defaults to a 'sd_dropzone' 
            folder inside the data directory.
        min_attach_score : float, optional
            The minimum match score required to consider a file matched, by default 55.0.
        ambiguity_margin : float, optional
            The minimum score difference required between the top match and the runner-up 
            to prevent ambiguous attachment, by default 6.0.
        """
        self.data_dir = Path(data_dir)
        self.dropzone_dir = Path(dropzone_dir) if dropzone_dir is not None else self.data_dir / "sd_dropzone"
        self.min_attach_score = float(min_attach_score)
        self.ambiguity_margin = float(ambiguity_margin)
        #: This folder's slot (read by GET /api/data/sd_scan_status for the live folder).
        self.progress = self.progress_for(self.dropzone_dir)

    @classmethod
    def progress_for(cls, dropzone_dir: Path) -> SDScanProgress:
        """The one scan slot of a drop-zone folder: services naming the same resolved
        folder (symlinks followed, existing or not yet) share it; other folders do not."""

        key = os.path.realpath(dropzone_dir)
        with cls._slots_lock:
            return cls._slots.setdefault(key, SDScanProgress())

    @staticmethod
    def _physical_filename_diagnostic(candidate_filename: str, expected_filename) -> dict:
        """Report board-filename provenance without promoting it to Run identity."""

        observed = str(candidate_filename)
        expected = str(expected_filename) if expected_filename else None
        if expected is None:
            status = "expected_filename_unavailable"
        elif observed.casefold() == expected.casefold():
            status = "match"
        else:
            status = "mismatch"
        return {
            "status": status,
            "expected_filename": expected,
            "observed_filename": observed,
            "scientific_identity_authority": "semantic_run_signature",
        }

    def scan(self, *, auto_attach: bool = False, wait_s: float = 0.0) -> dict:
        """
        Scans the dropzone and attempts to match files to runs.

        Parameters
        ----------
        auto_attach: bool, optional
            If True, confidently matched files will be automatically moved and 
            attached to their run folders, by default False.
        wait_s: float, optional
            How long to wait for a running scan before refusing, by default 0.

        Raises
        ------
        SDScanRunning
            Another scan is still running; nothing was inspected.

        Notes
        -----
every scan, including one with ``auto_attach=False``
        WRITES one ``_rejected/<file>.<sha256 prefix>.card_file_full.json``
        record for each full card file it finds (once per file content; a
        later scan keeps the existing record). The card file itself is never
        moved or changed. See ``_record_card_file_full``. A status read uses
        :meth:`preview` instead, which classifies the same way and writes
        nothing.

        operator: a file whose Run belongs to an ended
        campaign (or an ended/finished Main collection) is reported with action
        ``ended_campaign`` ("Belongs to ended campaign <id> Run <n>: not
        attached") and is never attached or moved; nothing is written for that
        campaign. -11-16 (STRICT) when the campaign's state file
        is absent, unreadable or malformed, the same action is reported with
        reason code ``campaign_state_unknown`` ("campaign state unknown: not
        attached"). See :mod:`eeg.protocols.sd_campaign_closure` for the rule.

        Returns
        -------
        dict
            A report containing the scan results, matches, and attachment actions.
        """
        # Ensure the dropzone directory exists
        self.dropzone_dir.mkdir(parents=True, exist_ok=True)
        if not self.progress.try_begin(total=0, wait_s=wait_s):
            raise SDScanRunning("An SD scan is already running; wait for it to finish, then try again.")
        try:
            return self._scan(auto_attach=auto_attach, record_rejections=True, track_progress=True)
        finally:
            self.progress.finish()

    def refreshed_listing(self) -> dict:
        """The listing returned after a manual attach or a duplicate deletion, which have
        already happened: a non-attaching scan once any running scan ends. If one is still
        running after the wait, the write-nothing :meth:`preview` with ``scan_skipped``;
        never :class:`SDScanRunning`."""

        try:
            return self.scan(auto_attach=False, wait_s=self.scan_wait_s)
        except SDScanRunning:
            return {**self.preview(), "scan_skipped": {
                "reason_code": "sd_scan_running",
                "message": "The change was made. Another SD scan is still running, so this list was not re-scanned.",
            }}

    def preview(self) -> dict:
        """The same classification as ``scan(auto_attach=False)``, writing NOTHING.

        For status reads (``GET /api/data/sd_dropzone``) no ``_rejected``
        record is written (an existing one is reported as
        ``rejection_record``), nothing is attached, and the drop-zone folder
        is not created. The explicit scan keeps writing the record.
        """

        if not self.dropzone_dir.is_dir():
            return {
                "dropzone_dir": str(self.dropzone_dir),
                "auto_attach": False,
                "files": [],
                "run_count": len(self._load_runs()),
                "duplicate_count": 0,
            }
        return self._scan(auto_attach=False, record_rejections=False)

    def listing(self) -> dict:
        """Item B5 (4-5 Dec sitting): what is in the drop zone, WITHOUT decoding any card file.

        ``preview`` classifies every file (it parses and matches each one; a 133 MB card file took more
        than 40 s), so the read-only route ``GET /api/data/sd_dropzone`` lists instead: per file its name,
        full path, size, modification time, whether its suffix is one the scan reads, and the full-card
        check (byte reads only, ``inspect_card_file_full``; no row is parsed, nothing is hashed). Writes
        nothing and does not create the folder. Matching, duplicates and attaching stay the explicit scan's
        (``scan``), the upload's and the attach press's, each of which still inspects the whole file."""

        folder = self.dropzone_dir.resolve()
        files = []
        if self.dropzone_dir.is_dir():
            for path in self._candidate_paths():
                try:
                    stat = path.stat()
                except OSError as exc:  # eeg-review F6: gone or unreadable since it was listed
                    files.append({"filename": path.name, "path": str(path.resolve()), "size_bytes": None,
                                  "modified_at": None, "supported": False, "reason_code": None,
                                  "reason": f"Could not be read: {exc.strerror or exc}", "card_file_full": None})
                    continue
                supported = path.suffix.lower() in self.SUPPORTED_SUFFIXES
                item = {
                    "filename": path.name,
                    "path": str(path.resolve()),
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                    "supported": supported,
                    "reason": None if supported else f"Unsupported suffix '{path.suffix}'",
                    "reason_code": None,
                    "card_file_full": None,
                }
                if supported:
                    try:
                        full = inspect_card_file_full(path)
                    except OSError as exc:
                        item["reason"] = f"Could not check the card file for capacity: {type(exc).__name__}: {exc}"
                        full = None
                    if full is not None:
                        item.update(reason=full.message(), reason_code=full.reason_code, card_file_full=full.to_dict())
                files.append(item)
        return {
            "dropzone_dir": str(folder),
            "classified": False,
            "note": "Listed only (no card file decoded). The Scan SD dropzone button matches and attaches.",
            "files": files,
        }

    def scan_expected_file(self, *, run_id: str, expected_filename: str) -> dict:
        """The drop-folder scan for ONE Run's expected card file (Preparation step 3b).

        The same classification and matching rule as :meth:`scan`, run on the
        single drop-folder file whose name is ``expected_filename`` (the file
        name the board reported when this Run's card file was opened). It is
        attached only when the scan's own decision is "attach" AND the selected
        Run is ``run_id``; no other file is looked at and no other Run can
        receive a file through this call. Refuses while another scan runs.

        Returns ``{"outcome", "filename", "message", "file"}`` where outcome is
        ``attached``, ``not_found``, ``refused`` (the file is unusable, e.g. a
        full card file), ``not_attached`` (the scan did not attach it to this
        Run) or ``scan_running``.
        """

        name = str(expected_filename or "")
        if not name or Path(name).name != name:
            raise ValueError("expected SD file name is unavailable")
        found = None
        if self.dropzone_dir.is_dir():
            found = next(
                (path for path in self._candidate_paths() if path.name.casefold() == name.casefold()),
                None,
            )
        if found is None:
            return {"outcome": "not_found", "filename": name, "file": None,
                    "message": f"{name} not found in the drop folder"}
        progress = self.progress
        if not progress.try_begin(total=1):
            return {"outcome": "scan_running", "filename": name, "file": None,
                    "message": f"{name} not scanned: an SD scan is already running; press again when it ends"}
        try:
            result = self._scan(
                auto_attach=True, record_rejections=True, track_progress=True,
                only_paths=(found,), attach_run_id=str(run_id),
            )
        finally:
            progress.finish()
        item = (result.get("files") or [{}])[0]
        action = item.get("action")
        if action == "attached" and item.get("selected_run_id") == str(run_id):
            return {"outcome": "attached", "filename": found.name, "file": item,
                    "message": f"attached {found.name}"}
        reason = str(item.get("reason") or "").strip().rstrip(".")
        if action == "unsupported":
            return {"outcome": "refused", "filename": found.name, "file": item,
                    "message": f"{found.name} was refused: {reason or 'the file cannot be read'}"}
        detail = reason or {
            "matched": "it matches another Run",
            "no_confident_match": "it does not match this check's Run",
            "ambiguous": "it matches more than one Run",
            "refused_filename": "the board reported a different file name for this Run",
            "attach_failed": "attaching it failed",
            "unreadable_signature": "its Run signature cannot be read",
            ENDED_CAMPAIGN_ACTION: "it belongs to an ended campaign",
        }.get(action, str(action or "unknown"))
        if action == "attach_failed":
            detail = str((item.get("attach_status") or {}).get("reason") or detail)
        return {"outcome": "not_attached", "filename": found.name, "file": item,
                "message": f"{found.name} was not attached: {detail}"}

    def scan_chosen_file(self, path: Path) -> dict:
        """S2 (pm224): inspect and attach ONLY ``path`` (a file in the drop zone, e.g. the
        one just uploaded), matched against every pending Run.

        The chosen file gets every check the full scan gives it: the full-card check
        with its durable ``_rejected`` record, the byte-duplicate check against the
        OTHER drop-zone files (a later twin of an earlier file is reported ``duplicate``
        and never attached, exactly as the full scan orders them), the filename gate,
        ambiguity, ended-campaign closure and the matching against all pending Runs.
        What it skips compared with :meth:`scan`: every OTHER drop-zone file is not
        inspected, attached, re-matched or recorded (no full-card record is written for
        it); the full scan (``Scan SD dropzone``) still does that.

        Raises :class:`SDScanRunning` while another scan runs (nothing inspected)."""

        chosen = Path(path)
        progress = self.progress
        if not progress.try_begin(total=1):
            raise SDScanRunning("An SD scan is already running; wait for it to finish, then try again.")
        try:
            twin = self._earlier_identical_file(chosen)
            if twin is not None:
                result = self._duplicate_only_report(chosen, twin)
            else:
                result = self._scan(
                    auto_attach=True, record_rejections=True, track_progress=True, only_paths=(chosen,),
                )
        finally:
            progress.finish()
        result["scan_scope"] = "chosen_file"
        return result

    def _earlier_identical_file(self, chosen: Path) -> Optional[Path]:
        """The full scan's duplicate rule for one file: the first drop-zone file (in the
        scan's order) with the same size, suffix and bytes, when that is not ``chosen``."""

        size, suffix = chosen.stat().st_size, chosen.suffix.lower()
        group = [p for p in self._candidate_paths()
                 if p.stat().st_size == size and p.suffix.lower() == suffix]
        if len(group) < 2 or chosen not in group:
            return None
        digest = file_sha256(chosen)
        for path in group:
            if path == chosen:
                return None
            if file_sha256(path) == digest:
                return path
        return None

    def _duplicate_only_report(self, chosen: Path, primary: Path) -> dict:
        """The item the full scan writes for a later byte duplicate (never attached)."""

        candidate = self._inspect_candidate(chosen, record_rejection=False)
        stat = chosen.stat()
        item = {
            **candidate.to_dict(),
            "path": str(chosen),
            "filename": chosen.name,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
            "action": "duplicate",
            "reason": f"Exact byte duplicate of {primary.name}",
            "duplicate_of": primary.name,
            "selected_run_id": None,
            "selected_hypothesis_name": None,
            "match": None,
            "matches": [],
            "attach_status": None,
            "campaign_closure": None,
        }
        run_records = self._load_runs(include_closed=True)
        return {
            "dropzone_dir": str(self.dropzone_dir),
            "auto_attach": True,
            "files": [item],
            "run_count": sum(1 for record in run_records if not record.get("campaign_closure")),
            "duplicate_count": 1,
        }

    def _scan(
        self,
        *,
        auto_attach: bool,
        record_rejections: bool,
        track_progress: bool = False,
        only_paths: Optional[tuple[Path, ...]] = None,
        attach_run_id: Optional[str] = None,
    ) -> dict:
        if auto_attach and not record_rejections:
            raise ValueError("An attaching scan always records its rejections")
        # Load all candidate runs that are missing an SD card file, including those
        # of an ended campaign: a file that is theirs is identified and reported
        # "not attached" instead of being left as an unexplained non-match.
        run_records = self._load_runs(include_closed=True)
        files = []
        candidate_paths = self._candidate_paths()
        if only_paths is not None:
            # scan_expected_file: the one named file only.
            wanted = {Path(path) for path in only_paths}
            candidate_paths = [path for path in candidate_paths if path in wanted]
        if track_progress:
            self.progress.begin(total=len(candidate_paths))
        duplicate_of: dict[Path, Path] = {}
        identity_groups: dict[tuple[int, str], list[Path]] = {}
        for path in candidate_paths:
            identity_groups.setdefault((path.stat().st_size, path.suffix.lower()), []).append(path)
        for group in identity_groups.values():
            if len(group) < 2:
                continue
            first_by_digest: dict[str, Path] = {}
            for path in group:
                digest = file_sha256(path)
                primary = first_by_digest.setdefault(digest, path)
                if primary != path:
                    duplicate_of[path] = primary
        primary_results: dict[Path, dict] = {}

        # Process each unarchived file in the dropzone
        for file_index, path in enumerate(candidate_paths, start=1):
            if track_progress:
                self.progress.update(file_index, path.name)
            if path in duplicate_of:
                primary_path = duplicate_of[path]
                primary = primary_results[primary_path]
                stat = path.stat()
                files.append({
                    **{
                        key: value for key, value in primary.items()
                        if key not in {
                            "path", "filename", "modified_at", "action", "reason",
                            "selected_run_id", "selected_hypothesis_name", "match",
                            "matches", "attach_status", "campaign_closure",
                        }
                    },
                    "path": str(path),
                    "filename": path.name,
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime, timezone.utc
                    ).isoformat(timespec="seconds"),
                    "action": "duplicate",
                    "reason": f"Exact byte duplicate of {primary_path.name}",
                    "duplicate_of": primary_path.name,
                    "selected_run_id": None,
                    "selected_hypothesis_name": None,
                    "match": None,
                    "matches": [],
                    "attach_status": None,
                    "campaign_closure": None,
                })
                continue
            candidate = self._inspect_candidate(path, record_rejection=record_rejections)
            signature_match = self._phase7a1_signature_match(candidate, run_records)
            matches = self._rank_matches(candidate, run_records, signature_match=signature_match)
            selected = matches[0] if matches else None
            action = "unmatched"
            attach_status = None

            # Determine the appropriate action based on confidence thresholds
            closure = (selected or {}).get("campaign_closure")
            if not candidate.supported:
                action = "unsupported"
            elif signature_match and signature_match["state"] == RunMatchState.CORRUPT_SIGNATURE.value:
                # an unreadable signature is not "ambiguous" -- no Run could be read from it at all.
                action = "unreadable_signature"
            elif signature_match and signature_match["state"] in {
                RunMatchState.AMBIGUOUS.value,
                RunMatchState.CONFLICTING_SIGNATURES.value,
            }:
                action = "ambiguous"
            elif (
                signature_match
                and signature_match["state"] == RunMatchState.MATCHED_INCOMPLETE.value
                and not card_file_links(signature_match["state"], signature_match.get("d103"))
            ):
                # beyond: not attached
                action = "no_confident_match"
            elif selected is None or selected["score"] < self.min_attach_score:
                action = "no_confident_match"
            elif self._is_ambiguous(selected, matches[1:] if len(matches) > 1 else []):
                action = "ambiguous"
            elif closure:
                # operator: the file belongs to an ended campaign
                # (or an ended/finished Main collection). Not attached, not moved,
                # nothing written for that campaign.
                action = ENDED_CAMPAIGN_ACTION
            elif (refusal := self._filename_refusal(candidate, selected)) is not None:
                # the file name the board reported must match (own code).
                action = "refused_filename"
                attach_status = {"status": "refused", "phase": "sd_filename_gate", **refusal.to_dict()}
            elif auto_attach and (attach_run_id is None or selected.get("run_id") == attach_run_id):
                # Attach only after a complete match decision.  On failure the
                # source remains in the dropzone so recovery never destroys the
                # operator's only copy.
                try:
                    attach_status = self._attach_candidate(candidate, selected)
                    action = "attached"
                except Exception as exc:
                    logger.exception(
                        "SD dropzone attachment failed for %s -> %s",
                        candidate.path,
                        selected.get("run_id"),
                    )
                    attach_status = {
                        "status": "error",
                        "phase": "dropzone_attach_failed",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                    action = "attach_failed"
            else:
                action = "matched"

            # Record the decision for this candidate file
            item = {
                    **candidate.to_dict(),
                    "action": action,
                    "campaign_closure": closure if action == ENDED_CAMPAIGN_ACTION else None,
                    "selected_run_id": selected["run_id"] if selected else None,
                    "selected_hypothesis_name": selected["hypothesis_name"] if selected else None,
                    "match": selected,
                    "matches": matches[:5],
                    "run_signature_match": signature_match,
                    "filename_diagnostic": (
                        selected.get("filename_diagnostic") if selected else None
                    ),
                    "attach_status": attach_status,
                }
            if action == ENDED_CAMPAIGN_ACTION:
                item["reason"] = closure.get("message")
            files.append(item)
            primary_results[path] = item

        return {
            "dropzone_dir": str(self.dropzone_dir),
            "auto_attach": bool(auto_attach),
            "files": files,
            # Attach targets only: a Run of an ended campaign is not one.
            "run_count": sum(1 for record in run_records if not record.get("campaign_closure")),
            "duplicate_count": len(duplicate_of),
        }

    def add_upload(self, *, filename: str, content: bytes, auto_attach: bool = True) -> dict:
        """
        Saves an uploaded SD file to the dropzone and triggers a scan.

        Parameters
        ----------
        filename : str
            The original name of the uploaded file.
        content : bytes
            The binary content of the file.
        auto_attach : bool, optional
            Whether to automatically attach the file if a match is found, by default True.

        Returns
        -------
        dict
            The scan results, augmented with upload paths.

        Raises
        ------
        SDScanRunning
            The file was saved, but another scan was still running after the wait.
        """
        self.dropzone_dir.mkdir(parents=True, exist_ok=True)

        def save() -> Path:
            # Save the file securely, renaming if a collision occurs
            destination = self._unique_dropzone_destination(self.dropzone_dir / _safe_sd_filename(filename))
            atomic_write_new_bytes(destination, content)
            return destination

        # Rescan the dropzone to evaluate the new file
        destination, result = self._add_then_scan(save, auto_attach=auto_attach)
        result["uploaded_file"] = destination.name
        result["uploaded_path"] = str(destination)
        return result

    def add_local_file(self, source_file: Path, *, auto_attach: bool = True) -> dict:
        """Copy a local SD file into the dropzone without buffering it in RAM.

        This is the canonical handoff for emulator output and for operator
        files already present on the server host.  Publication uses a private
        same-directory temporary file followed by ``os.replace`` so scanners
        never observe a partial copy.
        """

        source = Path(source_file)
        if not source.is_file():
            raise FileNotFoundError(source)
        if source.suffix.lower() not in self.SUPPORTED_SUFFIXES:
            raise ValueError(f"Unsupported SD suffix '{source.suffix}'")
        self.dropzone_dir.mkdir(parents=True, exist_ok=True)

        def copy() -> Path:
            destination = self._unique_dropzone_destination(self.dropzone_dir / _safe_sd_filename(source.name))
            temporary = destination.with_name(f".upload-{uuid.uuid4().hex[:12]}.tmp")
            try:
                shutil.copy2(source, temporary)
                if temporary.stat().st_size != source.stat().st_size:
                    raise OSError("Local SD copy size verification failed")
                os.replace(temporary, destination)
            except Exception:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
                raise
            return destination

        destination, result = self._add_then_scan(copy, auto_attach=auto_attach)
        result["uploaded_file"] = destination.name
        result["uploaded_path"] = str(destination)
        result["local_source_path"] = str(source)
        result["transport"] = "local_streaming_copy"
        return result

    def _add_then_scan(self, add: Callable[[], Path], *, auto_attach: bool) -> tuple[Path, dict]:
        """Add one file to the drop zone and run the full scan under ONE scan slot, so no
        other scan can take the new file in between. Waits for a running scan; if it is
        still running after the wait the file is added all the same (never lost) and
        :class:`SDScanRunning` names it."""

        progress = self.progress
        held = progress.try_begin(total=0, wait_s=self.scan_wait_s)
        try:
            destination = add()
            if not held:
                raise SDScanRunning(
                    f"{destination.name} is in the drop folder, but another SD scan is still running; it was "
                    "not inspected. Press Scan SD dropzone when that scan ends.",
                    uploaded_file=destination.name,
                )
            return destination, self._scan(auto_attach=auto_attach, record_rejections=True, track_progress=True)
        finally:
            if held:
                progress.finish()

    def _candidate_paths(self) -> list[Path]:
        """
        Retrieves a list of files in the dropzone, ignoring internal archives.

        Returns
        -------
        list[Path]
            A list of valid candidate file paths.
        """
        ignored_dirs = {"_attached", "_rejected"}
        paths = []
        for path in sorted(self.dropzone_dir.iterdir()):
            # Skip directories used for internal state tracking
            if path.is_dir() and path.name in ignored_dirs:
                continue
            if path.is_file():
                paths.append(path)
        return paths

    def _load_runs(self, *, include_closed: bool = False) -> list[dict]:
        """
        Loads all active ALIASING protocol runs that lack an SD card file.

        Parameters
        ----------
        include_closed: bool, optional
            False (default) only Runs a card file may be attached to. True:
            also the Runs of an ended (or earlier) campaign or an ended/finished
            Main collection, each carrying its ``campaign_closure`` -- so the
            scan can identify a card file as theirs and report it "not
            attached" (operator; ``sd_campaign_closure``).

        Returns
        -------
        list[dict]
            A list of dictionaries containing run metadata needed for matching.
        """
        closures = CampaignClosureReader(self.data_dir)
        records = []
        manifest_paths = run_record_paths(self.data_dir)
        # Glob for both compatibility runs and purpose-aware Phase 7A1 attempts.
        for manifest_path in sorted(manifest_paths):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

            # Filter out non-aliasing protocols or incomplete manifests
            hypothesis_name = str(manifest.get("hypothesis_name") or "")
            protocol = manifest.get("protocol") or {}
            protocol_hypothesis = str(protocol.get("hypothesis_name") or "")
            relative_parts = manifest_path.relative_to(self.data_dir).parts
            simple = manifest_path.name == "protocol_runtime.json"
            simple_run_dir = manifest_path.parents[2] if simple else None
            if simple:
                try:
                    parse_attempt_id(simple_run_dir.name)
                except ResearchProvenanceError:
                    continue
            phase7a1 = (
                simple
                or (
                    len(relative_parts) == 7
                    and relative_parts[0:2] == ("acquisition", "experiment1.v1")
                    and relative_parts[4] == "attempts"
                    and relative_parts[6] == "run_manifest.json"
                )
            )
            compatibility = manifest_path.parent.parent.name == ALIASING_HYPOTHESIS
            if (
                hypothesis_name != ALIASING_HYPOTHESIS
                or protocol_hypothesis != ALIASING_HYPOTHESIS
                or not (phase7a1 or compatibility)
                or not manifest.get("run_id")
                or not manifest.get("started_at")
            ):
                continue
                
            # Skip runs that already have an SD card attached successfully
            sd_card = manifest.get("sd_card") or {}
            transfer_status = sd_card.get("transfer_status") or {}
            if transfer_status.get("status") == "complete":
                continue
            # P22: a simple attempt records its attached card file only in its own
            # sd_card/transfer_status.json, not in protocol_runtime.json.
            try:
                own_status = json.loads(
                    ((simple_run_dir or manifest_path.parent) / "sd_card" / "transfer_status.json")
                    .read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                own_status = {}
            if isinstance(own_status, dict) and own_status.get("status") == "complete":
                continue

            # Calculate the true wall-clock duration of the run
            started_at = _parse_datetime(manifest.get("started_at"))
            stopped_at = _parse_datetime(manifest.get("stopped_at"))
            duration_s = None
            if started_at is not None and stopped_at is not None:
                duration_s = max(0.0, (stopped_at - started_at).total_seconds())

            attempt_key = manifest.get("attempt_key")
            if attempt_key is None:
                attempt_key = (manifest.get("scientific_identity") or {}).get(
                    "attempt_key"
                )
            # the campaign id is read from THIS attempt's own record.
            campaign_id = (manifest.get("operational_metadata") or {}).get("semantic_campaign_id")
            disposition_source = manifest
            if simple:
                try:
                    ordinary_manifest = json.loads(
                        (simple_run_dir / "run_manifest.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    attempt_key = (
                        ordinary_manifest.get("scientific_identity") or {}
                    ).get("attempt_key")
                    campaign_id = (
                        ordinary_manifest.get("operational_metadata") or {}
                    ).get("semantic_campaign_id")
                    disposition_source = ordinary_manifest
                except (OSError, json.JSONDecodeError):
                    attempt_key = None
                    campaign_id = None
                    disposition_source = {}

            # an attempt with a final disposition (aborted, excluded, accepted) can
            # never take a card file, so it is not offered as a match target at all.
            if (disposition_source.get("operational_metadata") or {}).get("disposition") in FINAL_DISPOSITIONS:
                continue

            # an attempt of an ended campaign / ended or finished Main
            # collection takes no card file (read from durable records only).
            # One definition with the per-Run upload gate (CampaignClosureReader.refuse_if_closed).
            purpose = attempt_purpose(disposition_source, manifest, relative_parts)
            closure = closures.closure_for(
                purpose=purpose,
                campaign_id=campaign_id,
                run_id=manifest.get("run_id") or (simple_run_dir or manifest_path.parent).name,
            )
            if closure is not None and not include_closed:
                continue

            # Package the criteria used for matching
            records.append(
                {
                    "run_dir": simple_run_dir or manifest_path.parent,
                    "run_id": manifest.get("run_id") or (simple_run_dir or manifest_path.parent).name,
                    "attempt_key": attempt_key,
                    "campaign_id": campaign_id,
                    "hypothesis_name": manifest.get("hypothesis_name") or manifest_path.parent.parent.name,
                    "started_at": started_at,
                    "stopped_at": stopped_at,
                    "duration_s": duration_s,
                    "sd_sample_rate_hz": ((manifest.get("sources") or {}).get("sd_card") or {}).get("sample_rate_hz"),
                    "expected_filename": sd_card.get("expected_filename"),
                    "expected_filenames": sd_card.get("expected_filenames") or [],
                    "sd_transfer_status": transfer_status.get("status"),
                    "phase7a1": phase7a1,
                    "campaign_closure": closure.to_dict() if closure is not None else None,
                }
            )
        return records

    @classmethod
    def _filename_refusal(
        cls, candidate: SDDropzoneCandidate, selected: dict
    ) -> Optional[SDFilenameGateError]:
        """The file-name refusal for ``candidate`` against its selected Run, if any."""

        try:
            check_board_filename(Path(selected["run_dir"]), cls.original_name(candidate.path))
        except SDFilenameGateError as refusal:
            return refusal
        return None

    def _phase7a1_signature_match(
        self,
        candidate: SDDropzoneCandidate,
        run_records: list[dict],
    ) -> Optional[dict]:
        """Match Phase 7A1 SD evidence only through its checksum-valid run signature."""

        if not candidate.supported:
            return None
        manifests_by_source: dict[str, list] = {}
        for record in run_records:
            if not record.get("phase7a1"):
                continue
            record_root = Path(record["run_dir"])
            try:
                artifacts = resolve_run_artifacts(record_root)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            evidence_path = artifacts.semantic_evidence
            if evidence_path is None:
                continue
            if not evidence_path.is_file():
                continue
            expected_ids = []
            expected_types = []
            identity_derivations = []
            evidence_attempt_keys = []
            evidence_campaign_ids = []
            evidence_run_ids = []
            try:
                for line in evidence_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    expected_ids.append(int(event["semantic_event_id_uint32"]))
                    expected_types.append(FrameType[str(event["frame_type"])])
                    identity_derivations.append(
                        str(
                            event.get("semantic_identity_derivation_version")
                            or HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
                        )
                    )
                    evidence_attempt_keys.append(event.get("attempt_key"))
                    evidence_campaign_ids.append(event.get("campaign_id"))
                    evidence_run_ids.append(str(event.get("run_id") or ""))
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                continue
            if not expected_ids or len(expected_ids) != len(expected_types):
                continue
            try:
                (
                    identity_derivation,
                    manifest_attempt_key,
                    manifest_campaign_id,
                ) = resolve_manifest_identity(
                    run_id=str(record["run_id"]),
                    record_attempt_key=record.get("attempt_key"),
                    record_campaign_id=record.get("campaign_id"),
                    derivations=identity_derivations,
                    evidence_attempt_keys=evidence_attempt_keys,
                    evidence_campaign_ids=evidence_campaign_ids,
                    evidence_run_ids=evidence_run_ids,
                )
            except IdentityMismatch:
                continue
            manifests_by_source.setdefault(artifacts.sd_source_kind, []).append(
                build_host_run_marker_manifest(
                    str(record["run_id"]),
                    attempt_key=manifest_attempt_key,
                    campaign_id=manifest_campaign_id,
                    identity_derivation_version=identity_derivation,
                    protocol_version=2,
                    expected_event_ids=expected_ids,
                    expected_frame_sequence=expected_types,
                )
            )
        if not manifests_by_source:
            return None
        results = []
        parse_errors: list[str] = []
        for source_kind, manifests in manifests_by_source.items():
            try:
                if source_kind == "physical_openbci_cyton_daisy":
                    parsed_rows = parse_openbci_cyton_daisy_sd(candidate.path)
                elif source_kind == "emulator_provisional":
                    parsed_rows = parse_provisional_sd_file(candidate.path)
                else:
                    raise ValueError(f"Unsupported authoritative SD source kind: {source_kind}")
                results.append(
                    match_sd_file_to_host_run(
                        candidate.path,
                        manifests,
                        parsed_rows=parsed_rows,
                    )
                )
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                parse_errors.append(f"{source_kind}: {exc}")
        identified = [result for result in results if result.canonical_run_id is not None]
        if len(identified) > 1:
            return {
                "state": RunMatchState.AMBIGUOUS.value,
                "canonical_run_id": None,
                "reason": "The candidate carries valid signatures for multiple source-specific Run authorities.",
            }
        if identified:
            result = identified[0]
        elif results:
            result = results[0]
        else:
            return {
                "state": RunMatchState.CORRUPT_SIGNATURE.value,
                "canonical_run_id": None,
                "reason": "; ".join(parse_errors),
            }
        return {
            "state": result.state.value,
            "canonical_run_id": result.canonical_run_id,
            "attempt_key": result.attempt_key,
            "campaign_id": result.campaign_id,
            "matching_version": result.matching_version,
            "identity_derivation_version": result.identity_derivation_version,
            "compact_run_tag": (
                result.compact_run_tag.hex()
                if result.compact_run_tag is not None
                else None
            ),
            "matched_semantic_event_ids": list(
                result.matched_semantic_event_ids
            ),
            "protocol_version": result.protocol_version,
            "reason": result.reason,
            # condition onsets this file lacks, and whether the file
            # may be attached (complete, or incomplete only within the rule).
            "d103": result.d103_record(),
            "decoded_frame_count": len(result.decoded.frames),
            "decode_diagnostic_count": len(result.decoded.diagnostics),
        }

    def _inspect_candidate(self, path: Path, *, record_rejection: bool = True) -> SDDropzoneCandidate:
        """
        Parses a file from the dropzone to extract duration and metadata.

        Parameters
        ----------
        path : Path
            The file to inspect.
        record_rejection : bool, optional
            True (scan, attach): a full card file's ``_rejected`` record is
            written. False (preview): pure classification -- nothing is
            written; an existing record is only looked up.

        Returns
        -------
        SDDropzoneCandidate
            A structured object representing the file's metadata.
        """
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        suffix = path.suffix.lower()
        
        # Short-circuit if the file is an image, binary, etc.
        if suffix not in self.SUPPORTED_SUFFIXES:
            return SDDropzoneCandidate(
                path=path,
                filename=path.name,
                size_bytes=stat.st_size,
                modified_at=modified.isoformat(timespec="seconds"),
                sample_rate_hz=None,
                duration_s=None,
                row_count=0,
                supported=False,
                reason=f"Unsupported suffix '{path.suffix}'",
            )

        # a full card file is unusable, whatever else it holds.
        try:
            full = inspect_card_file_full(path)
        except OSError as exc:
            return SDDropzoneCandidate(
                path=path,
                filename=path.name,
                size_bytes=stat.st_size,
                modified_at=modified.isoformat(timespec="seconds"),
                sample_rate_hz=None,
                duration_s=None,
                row_count=0,
                supported=False,
                reason=f"Could not check the card file for capacity: {type(exc).__name__}: {exc}",
            )
        if full is not None:
            return SDDropzoneCandidate(
                path=path,
                filename=path.name,
                size_bytes=stat.st_size,
                modified_at=modified.isoformat(timespec="seconds"),
                sample_rate_hz=None,
                duration_s=None,
                row_count=0,
                supported=False,
                reason=full.message(),
                reason_code=full.reason_code,
                card_file_full=full,
                rejection_record=(
                    self._record_card_file_full(path, full)
                    if record_rejection
                    else self._existing_card_file_full_record(path)
                ),
            )

        # Inspect the text rows to estimate the sample rate and duration
        try:
            metadata = _inspect_sd_rows(path)
        except Exception as exc:
            return SDDropzoneCandidate(
                path=path,
                filename=path.name,
                size_bytes=stat.st_size,
                modified_at=modified.isoformat(timespec="seconds"),
                sample_rate_hz=None,
                duration_s=None,
                row_count=0,
                supported=False,
                reason=str(exc),
            )

        return SDDropzoneCandidate(
            path=path,
            filename=path.name,
            size_bytes=stat.st_size,
            modified_at=modified.isoformat(timespec="seconds"),
            sample_rate_hz=metadata.get("sample_rate_hz"),
            duration_s=metadata.get("duration_s"),
            row_count=int(metadata.get("row_count") or 0),
            supported=True,
        )

    def _card_file_full_record_path(self, path: Path, digest: str) -> Path:
        return self.dropzone_dir / "_rejected" / f"{path.name}.{digest.removeprefix('sha256:')[:16]}.card_file_full.json"

    def _existing_card_file_full_record(self, path: Path) -> Optional[str]:
        """The ``_rejected`` record a scan already wrote for this file content, if any. Writes nothing."""

        try:
            record_path = self._card_file_full_record_path(path, file_sha256(path))
        except OSError:
            return None
        return str(record_path) if record_path.is_file() else None

    def _record_card_file_full(self, path: Path, finding: CardFileFullFinding) -> Optional[str]:
        """Log and durably record a full card file's rejection.

        The card file itself is never moved, renamed or changed (it may be the
        operator's only copy). One JSON record per file content is written
        under ``_rejected/`` (a directory the scan already skips), so the
        rejection survives a restart; a later scan reports the same rejection
        again and keeps the one record. A failure to write the record (a full
        host disk, say) is logged and the file is still rejected.
        """

        logger.error("SD dropzone: %s", finding.message())
        try:
            digest = file_sha256(path)
            record_path = self._card_file_full_record_path(path, digest)
            if record_path.is_file():
                return str(record_path)
            record = {
                **finding.to_dict(),
                "filename": path.name,
                "sha256": digest,
                "detected_at": _now(),
                "card_file_left_in_place": True,
            }
            atomic_write_new_bytes(
                record_path,
                (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
            return str(record_path)
        except FileExistsError:
            return str(record_path)
        except Exception as exc:
            logger.error(
                "SD dropzone: could not write the card_file_full record for %s: %s: %s",
                path.name,
                type(exc).__name__,
                exc,
            )
            return None

    def _rank_matches(
        self,
        candidate: SDDropzoneCandidate,
        run_records: list[dict],
        *,
        signature_match: Optional[dict] = None,
    ) -> list[dict]:
        """
        Scores a candidate file against all eligible run records.

        Scores are accumulated based on heuristic matches like explicit 
        filename expectations, recording durations, and file modification times.

        Parameters
        ----------
        candidate : SDDropzoneCandidate
            The file being scored.
        run_records : list[dict]
            The eligible runs.

        Returns
        -------
        list[dict]
            A list of match dictionaries sorted by score descending.
        """
        if not candidate.supported:
            return []

        candidate_mtime = _parse_datetime(candidate.modified_at)
        matches = []
        
        for record in run_records:
            if record.get("phase7a1"):
                if (
                    not signature_match
                    or not card_file_links(signature_match.get("state"), signature_match.get("d103"))
                    or signature_match.get("canonical_run_id") != record["run_id"]
                    or (
                        signature_match.get("attempt_key") is not None
                        and signature_match.get("attempt_key")
                        != record.get("attempt_key")
                    )
                    or signature_match.get("campaign_id") != record.get("campaign_id")
                ):
                    continue
                matches.append(
                    {
                        "score": 1000.0,
                        "run_id": record["run_id"],
                        "attempt_key": record.get("attempt_key"),
                        "hypothesis_name": record["hypothesis_name"],
                        "run_dir": str(record["run_dir"]),
                        "phase7a1": True,
                        "matched_by": ["semantic_run_signature"],
                        "run_duration_s": record.get("duration_s"),
                        "candidate_duration_s": candidate.duration_s,
                        "sd_marker_loss": signature_match.get("d103"),
                        "filename_diagnostic": self._physical_filename_diagnostic(
                            candidate.filename,
                            record.get("expected_filename"),
                        ),
                        "campaign_closure": record.get("campaign_closure"),
                    }
                )
                continue
            score = 0.0
            matched_by: list[str] = []

            # Exact filename matches (often supplied by emulators or APIs) grant massive confidence
            expected_names = [record.get("expected_filename"), *record.get("expected_filenames", [])]
            expected_names = [str(name) for name in expected_names if name]
            if candidate.filename in expected_names:
                score += 100.0
                matched_by.append("expected_filename")

            # Duration matches strongly correlate the physical file with the run timeline
            run_duration = record.get("duration_s")
            if run_duration and candidate.duration_s:
                diff = abs(float(run_duration) - float(candidate.duration_s))
                tolerance = max(5.0, float(run_duration) * 0.15)
                if diff <= tolerance:
                    score += 45.0
                    matched_by.append("duration")
                elif diff <= max(30.0, float(run_duration) * 0.5):
                    score += max(5.0, 25.0 - (diff / 2.0))
                    matched_by.append("loose_duration")

            # Modification time helps distinguish between sequential runs
            stopped_at = record.get("stopped_at")
            started_at = record.get("started_at")
            if candidate_mtime is not None and stopped_at is not None:
                delta_stop_s = abs((candidate_mtime - stopped_at).total_seconds())
                if delta_stop_s <= 1800:
                    score += 30.0
                    matched_by.append("mtime_near_stop")
                elif delta_stop_s <= 7200:
                    score += 15.0
                    matched_by.append("mtime_near_run")
            
            # Additional bounds checking for the mtime
            if candidate_mtime is not None and started_at is not None and stopped_at is not None:
                if started_at <= candidate_mtime <= stopped_at or 0 <= (candidate_mtime - stopped_at).total_seconds() <= 7200:
                    score += 10.0
                    matched_by.append("mtime_in_window")

            # Bonus points for sample rate alignment
            expected_rate = record.get("sd_sample_rate_hz")
            if expected_rate and candidate.sample_rate_hz:
                if abs(float(expected_rate) - float(candidate.sample_rate_hz)) <= 1.0:
                    score += 10.0
                    matched_by.append("sample_rate")

            # Bonus points if the run is explicitly flagged as missing its SD file
            if record.get("sd_transfer_status") != "complete":
                score += 5.0
                matched_by.append("sd_missing")

            # Only track runs that scored at least something
            if score > 0:
                matches.append(
                    {
                        "score": round(score, 2),
                        "run_id": record["run_id"],
                        "hypothesis_name": record["hypothesis_name"],
                        "run_dir": str(record["run_dir"]),
                        "matched_by": matched_by,
                        "run_duration_s": record.get("duration_s"),
                        "candidate_duration_s": candidate.duration_s,
                        "campaign_closure": record.get("campaign_closure"),
                    }
                )

        # Return matches sorted from highest to lowest score
        return sorted(matches, key=lambda item: item["score"], reverse=True)

    def _is_ambiguous(self, selected: dict, remaining_matches: list[dict]) -> bool:
        """
        Determines whether the top match is too close in score to the runner-up.

        Parameters
        ----------
        selected : dict
            The highest scoring match.
        remaining_matches : list[dict]
            The rest of the matches.

        Returns
        -------
        bool
            True if the match is ambiguous, preventing automatic attachment.
        """
        # Exact filename matches override ambiguity checks
        if "expected_filename" in selected.get("matched_by", []):
            return False
        if not remaining_matches:
            return False
            
        # Ambiguous if the difference between top and second is within the margin
        return float(selected["score"]) - float(remaining_matches[0]["score"]) < self.ambiguity_margin

    def attach_identified_candidate(
        self,
        *,
        filename: str,
        run_id: str,
        operator_identity: str,
        confirmation: bool,
    ) -> dict:
        """Attach a uniquely signature-identified pending Phase 7A1 file.

        A complete signature may be attached directly. An incomplete signature
        requires explicit operator confirmation and remains scientifically
        invalid/incomplete through the normal bundle finalizer.
        """

        if not operator_identity.strip():
            raise ValueError("Operator identity is required")
        if Path(filename).name != filename or filename != _safe_sd_filename(filename):
            raise ValueError("SD candidate filename is invalid")
        candidate_path = self.dropzone_dir / filename
        if candidate_path.is_symlink() or not candidate_path.is_file():
            raise FileNotFoundError(candidate_path)
        candidate = self._inspect_candidate(candidate_path)
        if candidate.card_file_full is not None:
            raise CardFileFullError(candidate.card_file_full)
        if not candidate.supported:
            raise ValueError(candidate.reason or "SD candidate is unsupported")
        run_records = self._load_runs(include_closed=True)
        signature = self._phase7a1_signature_match(candidate, run_records)
        if not signature or signature.get("canonical_run_id") != run_id:
            raise ValueError("SD signature does not uniquely identify the requested Run")
        state = str(signature.get("state") or "")
        if state not in {
            RunMatchState.MATCHED_COMPLETE.value,
            RunMatchState.MATCHED_INCOMPLETE.value,
        }:
            raise ValueError(f"SD signature is not attachable: {state or 'unknown'}")
        d103 = dict(signature.get("d103") or {})
        if state == RunMatchState.MATCHED_INCOMPLETE.value:
            # an incomplete file is attachable only when it loses at
            # most 3 condition onsets, never the first or the last, with its
            # Run-start and Run-end present. Anything beyond stays refused,
            # whatever the confirmation.
            # Within the rule the file is accepted like a complete one: no
            # operator confirmation is needed (the loss is recorded and shown).
            if not card_file_links(state, d103):
                raise SDMarkerLossError(d103)
        matching_records = [
            record for record in run_records
            if record.get("phase7a1") and record.get("run_id") == run_id
            and (
                signature.get("attempt_key") is None
                or record.get("attempt_key") == signature.get("attempt_key")
            )
            and record.get("campaign_id") == signature.get("campaign_id")
        ]
        if len(matching_records) != 1:
            raise ValueError("Requested Run is missing or ambiguous in the pending registry")
        record = matching_records[0]
        closure = record.get("campaign_closure")
        if closure:
            # operator: never attach to an ended campaign; nothing is written.
            raise CampaignClosedError(
                CampaignClosure(
                    reason_code=str(closure.get("reason_code")),
                    campaign_id=closure.get("campaign_id"),
                    run_label=str(closure.get("run") or ""),
                    message=str(closure.get("message") or "Belongs to an ended campaign: not attached"),
                )
            )
        # the file name the board reported when it opened the file must match.
        check_board_filename(Path(record["run_dir"]), self.original_name(candidate.path))
        selected = {
            "score": 1000.0 if state == RunMatchState.MATCHED_COMPLETE.value else 900.0,
            "run_id": run_id,
            "attempt_key": record.get("attempt_key"),
            "hypothesis_name": record["hypothesis_name"],
            "run_dir": str(record["run_dir"]),
            "phase7a1": True,
            "matched_by": [f"semantic_run_signature_{state}"],
            "run_signature_match": signature,
            "sd_marker_loss": d103,
            "run_duration_s": record.get("duration_s"),
            "candidate_duration_s": candidate.duration_s,
            "filename_diagnostic": self._physical_filename_diagnostic(
                candidate.filename,
                record.get("expected_filename"),
            ),
        }
        return self._attach_phase7a1_candidate(
            candidate,
            selected,
            operator_identity=operator_identity,
            provenance="dropzone_manual_identified_match",
            idempotency_prefix="dropzone-manual",
        )

    def _attach_phase7a1_candidate(
        self,
        candidate: SDDropzoneCandidate,
        selected: dict,
        *,
        operator_identity: str,
        provenance: str,
        idempotency_prefix: str,
    ) -> dict:
        run_dir = Path(selected["run_dir"])
        digest = file_sha256(candidate.path)
        finalized = RunBundleFinalizer(self.data_dir).attach_sd(
            run_dir,
            candidate.path,
            offered_name=self.original_name(candidate.path),
            fingerprint_verified=True,
            operator_identity=operator_identity,
            idempotency_key=(
                f"{idempotency_prefix}:"
                f"{selected.get('attempt_key') or selected['run_id']}:{digest}"
            ),
        )
        if finalized.get("format") == "simple_manifest":
            status = {
                "status": "complete",
                "phase": "experiment1_sd_imported",
                "format": "simple_manifest",
                "provenance": provenance,
                "size_bytes": finalized["size_bytes"],
                "source_digest": finalized["sha256"],
                "match": selected,
                "run_id": finalized["run_id"],
                "attempt_id": finalized["attempt_id"],
                "scientific_purpose": finalized["scientific_purpose"],
                "raw_file": finalized["raw_file"],
                "run_manifest": finalized["run_manifest"],
                "path": finalized["path"],
                "filename_diagnostic": selected.get("filename_diagnostic"),
                "sd_marker_loss": selected.get("sd_marker_loss"),
            }
            SDIngestService._write_status(run_dir, status)
            status["archived_dropzone_file"] = str(
                self._archive_candidate(candidate.path, selected["run_id"])
            )
            return status
        bundle_path = Path(finalized["path"])
        raw_evidence = next(
            (path for path in (bundle_path / "evidence").glob("sd-*") if path.is_file()),
            None,
        )
        status = {
            "status": "complete",
            "phase": "phase7a1_bundle_finalized",
            "provenance": provenance,
            "size_bytes": candidate.size_bytes,
            "source_digest": digest,
            "match": selected,
            "bundle_revision_id": finalized["revision"]["bundle_revision_id"],
            "bundle_path": finalized["path"],
            "bundle_revision": finalized["revision"],
            "bundle_seal": finalized["seal"],
            "seal_status": finalized["manifest"]["seal_status"],
            "sd_status": finalized["manifest"]["sd_status"],
            "raw_file": (
                raw_evidence.relative_to(run_dir).as_posix()
                if raw_evidence is not None
                else None
            ),
            "filename_diagnostic": selected.get("filename_diagnostic"),
            "sd_marker_loss": selected.get("sd_marker_loss"),
            "phase4b_file": (
                (bundle_path / "evidence" / "phase4b_finalization.v1.json")
                .relative_to(run_dir)
                .as_posix()
            ),
            "phase5_file": (
                (bundle_path / "evidence" / "phase5_finalization.v1.json")
                .relative_to(run_dir)
                .as_posix()
            ),
            "completed_at": _now(),
        }
        archived_path = self._archive_candidate(candidate.path, selected["run_id"])
        status["archived_dropzone_file"] = str(archived_path)
        ProtocolRunManager._update_manifest_file(
            run_dir,
            {"sd_card": {"transfer_status": status, "transfer": "complete"}},
        )
        SDIngestService._write_status(run_dir, status)
        return status

    def _attach_candidate(self, candidate: SDDropzoneCandidate, selected: dict) -> dict:
        """
        Moves a candidate file from the dropzone and attaches it to its run.

        Parameters
        ----------
        candidate : SDDropzoneCandidate
            The matched candidate file.
        selected : dict
            The selected run match details.

        Returns
        -------
        dict
            The final attachment status.
        """
        run_dir = Path(selected["run_dir"])
        if selected.get("phase7a1") and (
            is_simple_run_manifest(run_dir)
            or (run_dir / "acquisition_core" / "acquisition_core_seal.v1.json").is_file()
        ):
            return self._attach_phase7a1_candidate(
                candidate,
                selected,
                operator_identity=automatic_import_identity(run_dir),
                provenance="dropzone_auto_match",
                idempotency_prefix="dropzone",
            )

        # Delegate the actual parsing and copying to the host module helper
        attached = attach_sd_file_to_run(
            run_dir,
            candidate.path,
            provenance="dropzone_auto_match",
            offered_name=self.original_name(candidate.path),
        )
        
        status = {
            "status": "complete",
            "phase": "dropzone_auto_match",
            "provenance": "dropzone_auto_match",
            "raw_file": attached["raw_file"],
            "parsed_file": attached.get("parsed_file"),
            "marked_file": attached.get("marked_file"),
            "marker_alignment": attached.get("marker_alignment"),
            "size_bytes": attached["size_bytes"],
            "match": selected,
            "completed_at": _now(),
        }
        
        # Archive the original file so it doesn't get scanned again
        archived_path = self._archive_candidate(candidate.path, selected["run_id"])
        status["archived_dropzone_file"] = str(archived_path)
        
        # Update manifest state
        ProtocolRunManager._update_manifest_file(run_dir, {"sd_card": {"transfer_status": status, "transfer": "complete"}})
        SDIngestService._write_status(run_dir, status)
        return status

    def delete_exact_duplicate(self, *, filename: str, duplicate_of: str, operator: str = "") -> dict:
        """Delete only a verified extra byte-identical dropzone copy.

        Allowed before AND after the software is sealed: this is the operator explicit
        exception to the sealed-phase no-delete rule, for byte-identical card-file copies only. Both
        files are re-hashed here, immediately before deletion; the deletion is appended to a durable
        log with the checksum first, and if the log cannot be written nothing is deleted.
        """

        with _DUPLICATE_DELETE_LOCK:
            safe_name = _safe_sd_filename(filename)
            safe_primary = _safe_sd_filename(duplicate_of)
            if safe_name != filename or safe_primary != duplicate_of:
                raise ValueError("SD duplicate filename is invalid")
            if safe_name == safe_primary:
                raise ValueError("Duplicate and retained filenames must differ")
            target = self.dropzone_dir / safe_name
            primary = self.dropzone_dir / safe_primary
            if (
                target.is_symlink()
                or primary.is_symlink()
                or not target.is_file()
                or not primary.is_file()
            ):
                raise FileNotFoundError("Both dropzone files must exist as regular files")
            target_stat = target.stat()
            primary_stat = primary.stat()
            if target_stat.st_size != primary_stat.st_size:
                raise ValueError("Files are not exact byte duplicates; nothing was deleted")
            target_digest = file_sha256(target)
            primary_digest = file_sha256(primary)
            if target_digest != primary_digest:
                raise ValueError("Files are not exact byte duplicates; nothing was deleted")
            digest = primary_digest
            size_bytes = target_stat.st_size
            self._append_duplicate_deletion_log(
                {
                    "sha256": digest,
                    "deleted_file": safe_name,
                    "retained_file": safe_primary,
                    "size_bytes": size_bytes,
                    "operator": str(operator or ""),
                    "deleted_at": _now(),
                }
            )
            # Re-check the retained copy immediately before the unlink (it must still be the same bytes).
            if primary.is_symlink() or not primary.is_file() or file_sha256(primary) != digest:
                self._append_duplicate_deletion_log(
                    {"status": "aborted_not_deleted", "sha256": digest, "deleted_file": safe_name,
                     "retained_file": safe_primary, "operator": str(operator or ""), "deleted_at": _now()}
                )
                raise FileNotFoundError("The retained copy changed or vanished; nothing was deleted")
            try:
                target.unlink()
            except OSError:
                self._append_duplicate_deletion_log(
                    {"status": "aborted_not_deleted", "sha256": digest, "deleted_file": safe_name,
                     "retained_file": safe_primary, "operator": str(operator or ""), "deleted_at": _now()}
                )
                raise
            self._forget_original_name(target)
            return {
                "log_ref": DUPLICATE_DELETION_LOG_NAME,
                "status": "deleted_exact_duplicate",
                "deleted_file": safe_name,
                "retained_file": safe_primary,
                "size_bytes": size_bytes,
                "sha256": digest,
            }

    def _append_duplicate_deletion_log(self, row: dict) -> None:
        """Append-only JSON-lines log, fsynced before the file is deleted (raises OSError on failure)."""

        line = json.dumps({"schema_version": "sd_duplicate_deletion.v1", **row}, sort_keys=True) + "\n"
        fd = os.open(self.data_dir / DUPLICATE_DELETION_LOG_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        dir_fd = os.open(self.data_dir, os.O_RDONLY)  # the log's directory entry is durable too (first creation)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _archive_candidate(self, path: Path, run_id: str) -> Path:
        """
        Moves an attached candidate into the dropzone archive directory.

        Parameters
        ----------
        path : Path
            The file to archive.
        run_id : str
            The run ID to prepend to the filename.

        Returns
        -------
        Path
            The final archived path.
        """
        archive_dir = self.dropzone_dir / "_attached"
        archive_dir.mkdir(parents=True, exist_ok=True)
        base_name = f"{run_id}__{path.name}"
        destination = archive_dir / base_name
        
        # Handle filename collisions in the archive
        counter = 2
        while destination.exists():
            destination = archive_dir / f"{run_id}__{path.stem}_{counter}{path.suffix}"
            counter += 1
            
        original_record = self._names_dir(path.parent) / f"{path.name}.json"
        shutil.move(str(path), str(destination))
        try:
            original_record.unlink()
        except OSError:
            pass
        return destination

    @staticmethod
    def _unique_dropzone_destination(path: Path) -> Path:
        """
        Ensures a unique filename within the dropzone directory.

        Parameters
        ----------
        path : Path
            The desired path.

        Returns
        -------
        Path
            A path guaranteed not to overwrite an existing file.
        """
        if not path.exists():
            # A stale sidecar for this exact name (a failed or deleted earlier
            # upload) must never rename a later, unrelated file.
            SDDropzoneService._forget_original_name(path)
            return path
        counter = 2
        while True:
            candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
            if not candidate.exists():
                # the board-reported file name is checked against the name
                # the file arrived with, not the collision-renamed one; keep it.
                SDDropzoneService._remember_original_name(candidate, path.name)
                return candidate
            counter += 1

    @staticmethod
    def _names_dir(dropzone_dir: Path) -> Path:
        return Path(dropzone_dir) / "_names"

    @staticmethod
    def _remember_original_name(renamed: Path, original: str) -> None:
        """Record the upload's original name beside a collision-renamed dropzone file."""

        try:
            folder = SDDropzoneService._names_dir(renamed.parent)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{renamed.name}.json").write_text(
                json.dumps({"renamed": renamed.name, "original_name": original}),
                encoding="utf-8",
            )
        except OSError as exc:  # the file is then gated on its renamed name (fail closed)
            logger.error("SD dropzone: could not record the original name of %s: %s", renamed.name, exc)

    @staticmethod
    def _forget_original_name(path: Path) -> None:
        try:
            (SDDropzoneService._names_dir(Path(path).parent) / f"{Path(path).name}.json").unlink()
        except OSError:
            pass

    @staticmethod
    def original_name(path: Path) -> str:
        """The name a dropzone file arrived with (its own name unless it was collision-renamed)."""

        record = SDDropzoneService._names_dir(Path(path).parent) / f"{Path(path).name}.json"
        try:
            value = json.loads(record.read_text(encoding="utf-8")).get("original_name")
        except (OSError, ValueError, AttributeError):
            return Path(path).name
        return Path(str(value)).name if value else Path(path).name


