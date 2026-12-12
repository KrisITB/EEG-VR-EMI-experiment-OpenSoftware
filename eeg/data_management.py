"""Run Data Library and artifact-management services."""

from __future__ import annotations

import json
import logging
import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from eeg.run_screenshots import screenshot_file_saved
from eeg.contracts.path_authority import is_link_or_reparse, lexical_path
from eeg.file_management import (
    PREVIEW_MAX_BYTES,
    PREVIEW_SUFFIXES,
    TREE_MAX_ENTRIES,
    FileManagementPolicyError,
    atomic_write_new_bytes,
    authorize_operator_path,
    load_sd_upload_policy,
    private_zip_path,
    safe_response_filename,
    validate_sd_filename,
)
from eeg.impedance_artifacts import IMPEDANCE_BASELINES_CSV
from eeg.preregistration_qc import preregistration_run_qc
from eeg.protocols import ProtocolRunManager, attach_sd_file_to_run
from eeg.protocol_execution.markers import recorded_timing_qc_levels
from eeg.protocols.sd_card_full import CardFileFullError, inspect_card_file_full_bytes
from eeg.protocols.sd_campaign_closure import CampaignClosureReader
from eeg.protocols.sd_filename_gate import check_board_filename
from eeg.research_provenance import is_simple_run_manifest

ALIASING_HYPOTHESIS = "aliasing_nyquist_proof"


class DataManagementError(RuntimeError):
    """
    Custom exception for data management operational errors.
    """
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        """
        Initialize the error.

        Parameters
        ----------
        message : str
            The error description.
        status_code : int, optional
            The HTTP equivalent status code. Defaults to 400.
        """
        super().__init__(message)
        self.status_code = status_code


def _now() -> str:
    """
    Get the current time in ISO format.

    Returns
    -------
    str
        Current UTC time as an ISO formatted string.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path) -> dict:
    """
    Safely read and parse a JSON file.

    Parameters
    ----------
    path : Path
        The file path to read from.

    Returns
    -------
    dict
        The parsed JSON object, or an empty dictionary if it fails.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _safe_filename(filename: str) -> str:
    """
    Validate and extract a safe file name.

    Parameters
    ----------
    filename : str
        The proposed file name.

    Returns
    -------
    str
        The validated safe file name.

    Raises
    ------
    DataManagementError
        If the filename is empty or lacks a valid extension.
    """
    try:
        return validate_sd_filename(filename, load_sd_upload_policy())
    except FileManagementPolicyError as exc:
        raise DataManagementError(str(exc), status_code=exc.status_code) from exc


def _explicit_analysis_active(manifest: dict) -> Optional[bool]:
    """
    Check if the user explicitly enabled or disabled analysis for a run.

    Parameters
    ----------
    manifest : dict
        The run manifest data.

    Returns
    -------
    bool, optional
        True if enabled, False if disabled, None if not explicitly set.
    """
    dataset = manifest.get("dataset") or {}
    if "active_for_analysis" in dataset:
        return bool(dataset.get("active_for_analysis"))
    if "analysis_active" in manifest:
        return bool(manifest.get("analysis_active"))
    return None


def _analysis_input_status(run_dir: Path, manifest: dict) -> dict:
    """
    Validate that the minimum required data files exist for analysis.

    Parameters
    ----------
    run_dir : Path
        The root directory of the protocol run.
    manifest : dict
        The run's manifest metadata.

    Returns
    -------
    dict
        Status containing blockers and resolved paths to the required files.
    """
    run_dir = Path(run_dir).resolve(strict=False)
    files = manifest.get("files") or {}
    live_name = files.get("continuous_eeg") or "continuous_eeg.csv"
    markers_name = files.get("markers") or "lsl_markers.csv"
    blockers = []
    
    # Validate the continuous EEG path
    try:
        live_path = _safe_run_path(run_dir, str(live_name))
    except DataManagementError:
        live_path = run_dir / "continuous_eeg.csv"
        blockers.append("continuous EEG path escapes run directory")
        
    # Validate the markers path
    try:
        markers_path = _safe_run_path(run_dir, str(markers_name))
    except DataManagementError:
        markers_path = run_dir / "lsl_markers.csv"
        blockers.append("marker path escapes run directory")

    if not live_path.exists():
        blockers.append(f"missing {live_path.relative_to(run_dir).as_posix()}")
    if not markers_path.exists():
        blockers.append(f"missing {markers_path.relative_to(run_dir).as_posix()}")
        
    return {
        "analysis_ready": not blockers,
        "analysis_blockers": blockers,
        "run_dir": str(run_dir),
        "continuous_eeg": live_path.relative_to(run_dir).as_posix(),
        "markers": markers_path.relative_to(run_dir).as_posix(),
        "markers_present": markers_path.exists(),
    }


def _safe_run_path(run_dir: Path, value: str) -> Path:
    """
    Securely resolve a relative path to ensure it stays within the run directory.

    Parameters
    ----------
    run_dir : Path
        The base directory.
    value : str
        The relative path to resolve.

    Returns
    -------
    Path
        The fully resolved, safe path.

    Raises
    ------
    DataManagementError
        If the path attempts to escape the parent directory (directory traversal attack).
    """
    raw = str(value or "").strip().replace("\\", "/")
    path = Path(raw)
    
    # Block absolute paths or explicit relative traversal components
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise DataManagementError("Manifest file path escapes the run directory", status_code=400)
        
    root = run_dir.resolve(strict=False)
    resolved = (run_dir / path).resolve(strict=False)
    
    # Confirm the fully resolved path still sits inside the run_dir
    if resolved != root and root not in resolved.parents:
        raise DataManagementError("Manifest file path escapes the run directory", status_code=400)
    return resolved


def _repetition_note(manifest: dict) -> Optional[str]:
    """
    Extract any user-provided notes from the manifest.

    Parameters
    ----------
    manifest : dict
        The run manifest data.

    Returns
    -------
    str, optional
        The repetition note or general notes if present.
    """
    dataset = manifest.get("dataset") or {}
    config = manifest.get("config") or {}
    value = dataset.get("repetition_note")
    if value is None:
        value = config.get("repetition_note")
    if value is None:
        value = config.get("notes")
    if value is None:
        return None
    return str(value)


def _is_protocol_run_manifest(manifest: dict, manifest_path: Path) -> bool:
    """
    Admit only protocol-created H1 runs into the operator data library.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.
    manifest_path : Path
        The absolute path to the manifest file.

    Returns
    -------
    bool
        True if the manifest is a valid H1 protocol run.
    """
    if not manifest:
        return False
    run_dir = manifest_path.parent
    hypothesis_name = str(manifest.get("hypothesis_name") or "")
    protocol = manifest.get("protocol") or {}
    protocol_hypothesis = str(protocol.get("hypothesis_name") or "")
    
    # Enforce strict naming rules for aliasing runs
    if hypothesis_name != ALIASING_HYPOTHESIS:
        return False
    if protocol_hypothesis != ALIASING_HYPOTHESIS:
        return False
    if run_dir.parent.name != ALIASING_HYPOTHESIS:
        return False
    if not manifest.get("run_id") or not manifest.get("started_at"):
        return False
    return True


def _write_sd_status(run_dir: Path, status: dict) -> None:
    """
    Write SD card transfer status to the run directory.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.
    status : dict
        The transfer status dictionary.

    Returns
    -------
    None
    """
    sd_dir = run_dir / "sd_card"
    sd_dir.mkdir(parents=True, exist_ok=True)
    (sd_dir / "transfer_status.json").write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")


def _sample_rate(manifest: dict, source: str) -> Optional[float]:
    """
    Retrieve the specific sample rate from the manifest for a hardware source.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.
    source : str
        The data source (e.g., 'live', 'sd').

    Returns
    -------
    float, optional
        The recorded sample rate, or None if invalid.
    """
    value = ((manifest.get("sources") or {}).get(source) or {}).get("sample_rate_hz")
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return None
    return rate if rate > 0 else None


def _artifact_label(base: str, sample_rate_hz: Optional[float]) -> str:
    """
    Format a UI-friendly label for a data artifact, including its sample rate.

    Parameters
    ----------
    base : str
        The base name of the artifact.
    sample_rate_hz : float, optional
        The sample rate.

    Returns
    -------
    str
        The formatted label string.
    """
    if sample_rate_hz is None:
        return base
    rounded = int(sample_rate_hz) if float(sample_rate_hz).is_integer() else sample_rate_hz
    return f"{base} {rounded} Hz"


def _sd_csv_label(sample_rate_hz: Optional[float]) -> str:
    """
    Format the SD CSV label specifically.

    Parameters
    ----------
    sample_rate_hz : float, optional
        The sample rate.

    Returns
    -------
    str
        The formatted SD CSV label string.
    """
    if sample_rate_hz is None:
        return "SD CSV"
    rounded = int(sample_rate_hz) if float(sample_rate_hz).is_integer() else sample_rate_hz
    return f"SD {rounded} Hz CSV"


def _file_details(run_dir: Path, relative_path: Optional[str]) -> tuple[Optional[str], bool, Optional[int]]:
    """
    Retrieve details for a specific file relative to the run directory.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.
    relative_path : str, optional
        The path of the file relative to the run directory.

    Returns
    -------
    tuple
        A tuple containing (relative_path_string, is_present_bool, size_in_bytes).
    """
    run_dir = Path(run_dir).resolve(strict=False)
    if not relative_path:
        return None, False, None
    try:
        path = _safe_run_path(run_dir, relative_path)
    except DataManagementError:
        return str(relative_path), False, None
        
    if not path.exists() or not path.is_file():
        return path.relative_to(run_dir).as_posix(), False, None
    return path.relative_to(run_dir).as_posix(), True, path.stat().st_size


def _artifact(
    run_dir: Path,
    *,
    role: str,
    label: str,
    relative_path: Optional[str],
    required: bool = False,
    sample_rate_hz: Optional[float] = None,
    present_override: Optional[bool] = None,
) -> dict:
    """
    Build a standard dictionary representation for a data artifact.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.
    role : str
        The role of the artifact (e.g. 'continuous_eeg', 'markers').
    label : str
        The UI-friendly label for the artifact.
    relative_path : str, optional
        The path to the artifact relative to the run_dir.
    required : bool, optional
        Whether the artifact is strictly required. Defaults to False.
    sample_rate_hz : float, optional
        The sampling rate associated with the artifact. Defaults to None.
    present_override : bool, optional
        Override for the presence flag. Defaults to None.

    Returns
    -------
    dict
        The serializable artifact dictionary.
    """
    path, present, size_bytes = _file_details(run_dir, relative_path)
    if present_override is not None:
        present = bool(present_override)
    return {
        "role": role,
        "label": label,
        "path": path,
        "present": present,
        "required": bool(required),
        "size_bytes": size_bytes,
        "sample_rate_hz": sample_rate_hz,
    }


def _discover_raw_sd_file(run_dir: Path) -> Optional[str]:
    """
    Find the original, raw SD file uploaded by the user, ignoring system-generated files.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.

    Returns
    -------
    str, optional
        The relative path to the raw SD file if found.
    """
    sd_dir = run_dir / "sd_card"
    if not sd_dir.exists():
        return None
    # Known files that are generated by the pipeline, not uploaded by the user
    generated = {
        "sd_card_eeg_250hz.csv",
        "sd_card_eeg_250hz_marked.csv",
        "transfer_status.json",
    }
    candidates = [
        path
        for path in sd_dir.iterdir()
        if path.is_file()
        and path.name not in generated
        and path.suffix.lower() in {".txt", ".csv"}
    ]
    if not candidates:
        return None
    # Return the first matching file alphabetically
    return sorted(candidates, key=lambda item: item.name.lower())[0].relative_to(run_dir).as_posix()


def _latest_report_path(run_dir: Path) -> Optional[str]:
    """
    Find the path to the most recently generated analysis report.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.

    Returns
    -------
    str, optional
        The relative path to the report, or None if no report exists.
    """
    # Search for the modular analysis reports
    report_root = run_dir / "analysis_reports"
    if not report_root.exists():
        return None
    reports = [path for path in report_root.glob("*/report_manifest.json") if path.is_file()]
    if not reports:
        return None
    # Select the most recently modified report manifest
    latest = max(reports, key=lambda path: path.stat().st_mtime)
    return latest.relative_to(run_dir).as_posix()


def _operator_blocker(message: str) -> str:
    """
    Map internal error messages to user-friendly UI blocker descriptions.

    Parameters
    ----------
    message : str
        The internal error message.

    Returns
    -------
    str
        The UI-friendly error description.
    """
    text = str(message or "")
    lower = text.lower()
    if "continuous_eeg" in lower or "live eeg" in lower:
        return "Live EEG file is missing."
    if "marker" in lower or "lsl_markers" in lower:
        return "Marker file is missing."
    if "epoch" in lower:
        return "Epoch map is missing."
    if "marked sd" in lower or "marked_sd" in lower or "sd_card_eeg_250hz_marked" in lower:
        return "Marked SD CSV is missing."
    if "sd csv" in lower or "sd_card" in lower:
        return "SD file is missing."
    if "escapes" in lower:
        return "Manifest contains an unsafe file path."
    return text


def _run_artifacts(run_dir: Path, manifest: dict, input_status: dict) -> list[dict]:
    """
    Compile a structured list of all data artifacts associated with a run.

    Parameters
    ----------
    run_dir : Path
        The root directory of the run.
    manifest : dict
        The run manifest dictionary.
    input_status : dict
        The analysis input status, determining if key files are present.

    Returns
    -------
    list of dict
        A list of standardized artifact dictionaries for the UI.
    """
    files = manifest.get("files") or {}
    sd_card = manifest.get("sd_card") or {}
    transfer_status = sd_card.get("transfer_status") or {}
    lsl_rate = _sample_rate(manifest, "lsl")
    sd_rate = _sample_rate(manifest, "sd_card")

    # Determine epoch file presence (fallback to manifest epochs if missing)
    epoch_path = files.get("epoch_intervals") or "epoch_intervals.csv"
    epoch_file_path, epoch_file_present, _size = _file_details(run_dir, epoch_path)
    has_manifest_epochs = bool(manifest.get("condition_events"))

    raw_sd = transfer_status.get("raw_file") or _discover_raw_sd_file(run_dir)
    parsed_sd = transfer_status.get("parsed_file") or "sd_card/sd_card_eeg_250hz.csv"
    marked_sd = transfer_status.get("marked_file") or "sd_card/sd_card_eeg_250hz_marked.csv"
    latest_report = _latest_report_path(run_dir)

    return [
        _artifact(
            run_dir,
            role="live_eeg",
            label=_artifact_label("Live EEG", lsl_rate),
            relative_path=input_status["continuous_eeg"],
            required=True,
            sample_rate_hz=lsl_rate,
        ),
        _artifact(run_dir, role="markers", label="Markers", relative_path=input_status["markers"], required=True),
        _artifact(
            run_dir,
            role="epoch_map",
            label="Epoch map",
            relative_path=epoch_file_path or "run_manifest.json",
            required=True,
            present_override=epoch_file_present or has_manifest_epochs,
        ),
        _artifact(
            run_dir,
            role="stimulus_sequence",
            label="Stimulus sequence",
            relative_path=files.get("stimulus_sequence"),
        ),
        _artifact(
            run_dir,
            role="timing_qc",
            label="Timing QC",
            relative_path=files.get("timing_qc_json") or files.get("timing_qc") or "timing_qc.json",
        ),
        _artifact(
            run_dir,
            role="impedance_baselines",
            label="Impedance pre/post",
            relative_path=files.get("impedance_baselines") or IMPEDANCE_BASELINES_CSV,
        ),
        _artifact(run_dir, role="raw_sd", label="Raw SD", relative_path=raw_sd, sample_rate_hz=sd_rate),
        _artifact(run_dir, role="sd_csv", label=_sd_csv_label(sd_rate), relative_path=parsed_sd, sample_rate_hz=sd_rate),
        _artifact(run_dir, role="marked_sd_csv", label="Marked SD CSV", relative_path=marked_sd, required=True, sample_rate_hz=sd_rate),
        _artifact(run_dir, role="report", label="Report", relative_path=latest_report),
    ]


def _effective_sd_status(manifest: dict, artifacts: list[dict]) -> str:
    """
    Determine the overall SD card processing status based on file presence.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.
    artifacts : list of dict
        The list of artifact dictionaries for the run.

    Returns
    -------
    str
        The effective status (e.g., 'marked', 'converted', 'attached', 'needs_review', 'missing').
    """
    by_role = {artifact["role"]: artifact for artifact in artifacts}
    
    # Progress is determined by the most advanced stage of file processing completed
    if by_role.get("marked_sd_csv", {}).get("present"):
        return "marked"
    if by_role.get("sd_csv", {}).get("present"):
        return "converted"
    if by_role.get("raw_sd", {}).get("present"):
        return "attached"
        
    sd_card = manifest.get("sd_card") or {}
    transfer_status = sd_card.get("transfer_status") or {}
    status = str(transfer_status.get("status") or sd_card.get("status") or "").lower()
    
    if status in {"ambiguous", "no_confident_match", "unsupported"}:
        return "needs_review"
    return "missing"


def _planned_epoch_count(manifest: dict) -> int:
    """
    Extract the expected number of stimulus epochs based on protocol configuration.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.

    Returns
    -------
    int
        The planned number of epochs, or 0 if undefined.
    """
    protocol = manifest.get("protocol") or {}
    config = manifest.get("config") or {}
    sequence = config.get("aliasing_sequence") or {}
    
    # Try different configuration locations where this might be defined
    candidates = [
        protocol.get("planned_block_count"),
        sequence.get("epoch_count"),
        sequence.get("sequence_length"),
        len(config.get("presentation_order_rates") or []),
    ]
    
    for value in candidates:
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            return count
    return 0


def _condition_event_counts(manifest: dict) -> dict:
    """
    Count the number of recorded condition start and end markers.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary containing condition events.

    Returns
    -------
    dict
        A dictionary with counts for 'starts', 'ends', and fully 'closed_epochs'.
    """
    starts = 0
    ends = 0
    
    for event in manifest.get("condition_events") or []:
        event_name = str(event.get("event") or "").lower()
        marker_type = str(event.get("marker_type") or event.get("type") or "").upper()
        
        if event_name == "start" or marker_type == "CONDITION_START":
            starts += 1
        elif event_name == "end" or marker_type == "CONDITION_END":
            ends += 1
            
    # The number of cleanly recorded full epochs is limited by the minimum of starts and ends
    return {"starts": starts, "ends": ends, "closed_epochs": min(starts, ends)}


def _post_impedance_present(manifest: dict) -> bool:
    """
    Check if a post-flight impedance check was recorded.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.

    Returns
    -------
    bool
        True if post-flight impedance data exists.
    """
    baselines = manifest.get("impedance_baselines") or {}
    return bool(manifest.get("impedance_baseline_post") or baselines.get("post"))


def _run_completion_status(manifest: dict) -> dict:
    """
    Evaluate if the hardware data collection phase was completed successfully.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.

    Returns
    -------
    dict
        A status dictionary summarizing completeness, blockers, and run state.
    """
    status = str(manifest.get("status") or "").lower()
    planned_epochs = _planned_epoch_count(manifest)
    counts = _condition_event_counts(manifest)
    
    # Verify we hit the target number of stimulus presentation cycles
    stimulus_complete = bool(planned_epochs and counts["starts"] >= planned_epochs and counts["ends"] >= planned_epochs)
    closed_cleanly = status in {"ended", "stopped", "complete"}
    post_impedance = _post_impedance_present(manifest)
    blockers = []

    if status == "aborted":
        blockers.append("Run was aborted.")
    elif not closed_cleanly:
        blockers.append("Run did not close cleanly.")
        
    if planned_epochs and not stimulus_complete:
        blockers.append(
            f"Stimulus sequence incomplete ({counts['closed_epochs']}/{planned_epochs} epochs closed)."
        )
        
    if not post_impedance:
        blockers.append("Post-flight impedance baseline is missing.")

    complete = closed_cleanly and stimulus_complete and post_impedance
    
    if complete:
        state = "complete"
        label = "Complete run"
    elif status == "aborted":
        state = "aborted"
        label = "Aborted run"
    else:
        state = "incomplete"
        label = "Incomplete run"

    return {
        "state": state,
        "label": label,
        "status": status or "unknown",
        "complete": complete,
        "planned_epochs": planned_epochs,
        "condition_starts": counts["starts"],
        "condition_ends": counts["ends"],
        "closed_epochs": counts["closed_epochs"],
        "post_impedance_present": post_impedance,
        "blockers": blockers,
    }


def _analysis_readiness(input_status: dict, artifacts: list[dict], manifest: dict) -> dict:
    """
    Determine if a run has all prerequisites satisfied to begin data analysis.

    Parameters
    ----------
    input_status : dict
        The file input status dictionary.
    artifacts : list of dict
        The detailed list of UI artifacts.
    manifest : dict
        The run manifest dictionary.

    Returns
    -------
    dict
        A dictionary containing readiness state and an aggregated list of blockers.
    """
    completion = _run_completion_status(manifest)
    blockers = list(completion["blockers"])
    
    # Merge file input blockers and map them to UI-friendly text
    blockers.extend(_operator_blocker(item) for item in input_status["analysis_blockers"])
    
    # Verify that all strictly required artifacts are physically present
    required_missing = [
        artifact
        for artifact in artifacts
        if artifact.get("required") and not artifact.get("present")
    ]
    
    for artifact in required_missing:
        message = _operator_blocker(f"missing {artifact.get('label') or artifact.get('role')}")
        if message not in blockers:
            blockers.append(message)

    run_dir = Path(input_status.get("run_dir") or ".")
    preregistration_qc = preregistration_run_qc(run_dir, manifest)
    blockers.extend(preregistration_qc.get("blockers") or [])
    blockers = list(dict.fromkeys(blockers))
            
    ready = not blockers
    return {
        "ready": ready,
        "status": "ready" if ready else "blocked",
        "label": "Ready for analysis" if ready else "Analysis blocked",
        "blockers": blockers,
        "run_completion": completion,
        "preregistration_qc": preregistration_qc,
    }


@dataclass(frozen=True)
class DownloadArtifact:
    """
    Data model representing a file prepared for client-side download.
    
    Attributes
    ----------
    path : Path
        The file to stream.
    filename : str
        The suggested file name for the download prompt.
    media_type : str
        The HTTP content type (MIME type).
    cleanup_after_response : bool
        Whether the route must delete the path after streaming it.
    """
    path: Path
    filename: str
    media_type: str
    cleanup_after_response: bool = False


class DataManagementService:
    """
    Owns safe file browsing, run deletion, downloads, and SD attachment logic.
    Provides the core logic for the Data Explorer UI in the control surface.
    """

    def __init__(self, *, data_dir: Path = Path("data")) -> None:
        """
        Initialize the DataManagementService.

        Parameters
        ----------
        data_dir : Path, optional
            The base directory where all data is stored. Defaults to "data".
        """
        self.data_dir = Path(data_dir).resolve(strict=False)

    def _data_relative(self, path: str | Path) -> str:
        """Represent an authorized path relative to the undecorated data root."""

        return lexical_path(path).relative_to(lexical_path(self.data_dir)).as_posix()

    def tree(self, relative_path: str = "") -> dict:
        """
        List the contents of a directory, returning a tree structure.

        Parameters
        ----------
        relative_path : str, optional
            The path to explore, relative to the data root. Defaults to "".

        Returns
        -------
        dict
            A tree dictionary containing root, path, and sorted child entries.
            
        Raises
        ------
        DataManagementError
            If the path is not found or is not a directory.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        target = self._resolve_relative(relative_path, allow_root=True)
        if not target.exists():
            raise DataManagementError("Path not found", status_code=404)
        if not target.is_dir():
            raise DataManagementError("Path is not a directory", status_code=400)

        entries = []
        children = sorted(target.iterdir(), key=lambda item: item.name.lower())
        for child in children:
            if len(entries) >= TREE_MAX_ENTRIES:
                break
            if is_link_or_reparse(child):
                continue
            try:
                authorized = authorize_operator_path(
                    self.data_dir,
                    self._data_relative(child),
                )
                stat = authorized.lstat()
            except (FileManagementPolicyError, OSError):
                continue
            entries.append(
                {
                    "name": authorized.name,
                    "path": self._data_relative(authorized),
                    "type": "directory" if authorized.is_dir() else "file",
                    "size_bytes": stat.st_size if authorized.is_file() else None,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                }
            )
        return {
            "root": str(self.data_dir),
            "path": self._data_relative(target) if lexical_path(target) != lexical_path(self.data_dir) else "",
            "entries": entries,
            "entry_limit": TREE_MAX_ENTRIES,
            "truncated": len(children) > TREE_MAX_ENTRIES,
        }

    def list_runs(self) -> list[dict]:
        """
        Scan the data directory and compile metadata for all valid protocol runs.

        Returns
        -------
        list of dict
            A sorted list of UI-ready run dictionary definitions, ordered newest first.
        """
        runs = []
        for manifest_path in sorted(self.data_dir.glob("*/*/run_manifest.json")):
            manifest = _read_json(manifest_path)
            # Filter out corrupt manifests or directories that don't belong
            if not manifest or not _is_protocol_run_manifest(manifest, manifest_path):
                continue
                
            run_dir = manifest_path.parent
            config = manifest.get("config") or {}
            
            # Recompute derived states so we don't have to trust stale metadata
            input_status = _analysis_input_status(run_dir, manifest)
            artifacts = _run_artifacts(run_dir, manifest, input_status)
            analysis_readiness = _analysis_readiness(input_status, artifacts, manifest)
            
            analysis_ready = bool(analysis_readiness["ready"])
            run_completion = analysis_readiness["run_completion"]
            
            # An explicitly disabled run stays disabled, but an enabled run must also be 'ready'
            explicit_active = _explicit_analysis_active(manifest)
            active = (analysis_ready if explicit_active is None else explicit_active) and analysis_ready
            
            runs.append(
                {
                    "run_id": manifest.get("run_id") or run_dir.name,
                    "hypothesis_name": manifest.get("hypothesis_name") or run_dir.parent.name,
                    "status": manifest.get("status"),
                    "started_at": manifest.get("started_at"),
                    "stopped_at": manifest.get("stopped_at"),
                    "run_dir": str(run_dir),
                    "relative_path": self._data_relative(run_dir),
                    "protocol": manifest.get("protocol") or {},
                    "config": config,
                    "analysis_active": active,
                    "analysis_ready": analysis_ready,
                    "analysis_blockers": analysis_readiness["blockers"],
                    "analysis_readiness": analysis_readiness,
                    "run_completion": run_completion,
                    "effective_sd_status": _effective_sd_status(manifest, artifacts),
                    "artifacts": artifacts,
                    "timing_qc": manifest.get("timing_qc") or {},
                    # the levels this Run recorded, read from its own summary on disk
                    # (an older summary is reported as pre-schema, never filled from live config).
                    "timing_qc_levels": recorded_timing_qc_levels(manifest.get("timing_qc")),
                    "dataset": {
                        "active_for_analysis": active,
                        "analysis_ready": analysis_ready,
                        "analysis_blockers": analysis_readiness["blockers"],
                        "analysis_readiness": analysis_readiness,
                        "run_completion": run_completion,
                        "repetition_note": _repetition_note(manifest),
                        "operator_label": config.get("operator_label"),
                        "updated_at": (manifest.get("dataset") or {}).get("updated_at"),
                    },
                    "sd_card": manifest.get("sd_card") or {},
                    "webxr": manifest.get("webxr") or {},
                }
            )
        seen_run_ids = {str(item.get("run_id")) for item in runs}
        for state_path in sorted(self.data_dir.glob(
            "acquisition/experiment1.v1/*/run-*/attempts/*/attempt_state/current.v1.json"
        )):
            attempt = _read_json(state_path)
            run_dir = state_path.parent.parent
            run_id = str(attempt.get("run_id") or run_dir.name)
            if not attempt or run_id in seen_run_ids:
                continue
            legacy_manifest = _read_json(run_dir / "run_manifest.json")
            lifecycle = _read_json(run_dir / "run_lifecycle.v1.json")
            purpose = attempt.get("scientific_purpose")
            message = (
                "Extraction and current-result generation are unavailable "
                "for this bundle until Phase 7A2."
            )
            runs.append({
                "run_id": run_id,
                "hypothesis_name": "aliasing_nyquist_proof",
                "experiment_id": "experiment1.v1",
                "status": legacy_manifest.get("status") or attempt.get("status"),
                "started_at": legacy_manifest.get("started_at") or attempt.get("created_at"),
                "stopped_at": legacy_manifest.get("stopped_at"),
                "run_dir": str(run_dir),
                "relative_path": self._data_relative(run_dir),
                "protocol": legacy_manifest.get("protocol") or {},
                "config": legacy_manifest.get("config") or {},
                "scientific_purpose": purpose,
                "allocation_slot_ref": attempt.get("allocation_slot_ref"),
                "allocation_slot_entry_digest": attempt.get("allocation_slot_entry_digest"),
                "consumes_formal_slot": False,
                "formal_slot_effect": "none",
                "formal_slot_status": "blocked_unapproved",
                "analysis_active": False,
                "analysis_ready": False,
                "analysis_blockers": [message],
                "analysis_readiness": {"ready": False, "blockers": [message]},
                "run_completion": lifecycle.get("state") or attempt.get("status"),
                "effective_sd_status": lifecycle.get("sd_status") or "awaiting_sd",
                "artifacts": {
                    "acquisition_core": (run_dir / "acquisition_core" / "acquisition_core_seal.v1.json").exists(),
                    "latest_bundle_revision_id": lifecycle.get("latest_bundle_revision_id"),
                },
                "timing_qc": legacy_manifest.get("timing_qc") or {},
                # the levels this Run recorded, read from its own summary on disk
                # (an older summary is reported as pre-schema, never filled from live config).
                "timing_qc_levels": recorded_timing_qc_levels(legacy_manifest.get("timing_qc")),
                "dataset": {
                    "active_for_analysis": False,
                    "analysis_ready": False,
                    "analysis_blockers": [message],
                    "repetition_note": _repetition_note(legacy_manifest),
                    "operator_label": (legacy_manifest.get("config") or {}).get("operator_label"),
                    "updated_at": lifecycle.get("updated_at"),
                },
                "sd_card": {"status": lifecycle.get("sd_status") or "awaiting_sd"},
                "webxr": legacy_manifest.get("webxr") or {},
                "downstream_operations": {
                    "extraction_available": False,
                    "current_result_generation_available": False,
                    "message": message,
                    "available_from_phase": "Phase 7A2",
                },
            })
            seen_run_ids.add(run_id)
        return sorted(runs, key=lambda item: item.get("started_at") or "", reverse=True)

    def list_bin(self) -> list[dict]:
        """
        List all deleted runs residing in the local recycle bin (.trash).

        Returns
        -------
        list of dict
            A sorted list of trashed run dictionaries.
        """
        items = []
        trash_root = self._trash_root()
        if not trash_root.exists():
            return items
            
        for manifest_path in sorted(trash_root.glob("*/*/run_manifest.json")):
            manifest = _read_json(manifest_path)
            run_dir = manifest_path.parent
            core_manifest = _read_json(
                run_dir / "acquisition_core" / "acquisition_core_manifest.v1.json"
            )
            phase7_pending = bool(
                core_manifest.get("schema_version") == "acquisition_core_manifest.v1"
                and core_manifest.get("scientific_purpose")
                in {"PIPELINE_TEST", "TECHNICAL_VALIDATION", "TECHNICAL_PILOT"}
            )
            if not manifest or (
                not phase7_pending
                and not _is_protocol_run_manifest(manifest, manifest_path)
            ):
                continue

            bin_namespace = run_dir.parent.name
            source_hypothesis = manifest.get("hypothesis_name") or bin_namespace
            
            # Still process artifacts to let operators inspect what was deleted
            input_status = _analysis_input_status(run_dir, manifest)
            artifacts = _run_artifacts(run_dir, manifest, input_status)
            bin_meta = manifest.get("bin") or {}
            
            items.append(
                {
                    "trash_id": run_dir.name,
                    "run_id": manifest.get("run_id") or run_dir.name,
                    "hypothesis_name": bin_namespace,
                    "source_hypothesis_name": source_hypothesis,
                    "scientific_purpose": core_manifest.get("scientific_purpose"),
                    "can_delete_permanently": phase7_pending,
                    "status": "in_bin",
                    "started_at": manifest.get("started_at"),
                    "stopped_at": manifest.get("stopped_at"),
                    "deleted_at": bin_meta.get("deleted_at"),
                    "original_relative_path": bin_meta.get("original_relative_path")
                    or f"{source_hypothesis}/{manifest.get('run_id') or run_dir.name}",
                    "relative_path": self._data_relative(run_dir),
                    "run_dir": str(run_dir),
                    "effective_sd_status": _effective_sd_status(manifest, artifacts),
                    "artifacts": artifacts,
                    "dataset": manifest.get("dataset") or {},
                    "bin": bin_meta,
                }
            )
        return sorted(items, key=lambda item: item.get("deleted_at") or item.get("started_at") or "", reverse=True)

    def list_experiments(self, runs: Optional[list[dict]] = None) -> list[dict]:
        """
        Group individual protocol runs by hypothesis into cohesive experiments.

        Parameters
        ----------
        runs : list of dict, optional
            A pre-computed list of runs (to avoid redundant disk reads).

        Returns
        -------
        list of dict
            A list of experiment summaries, ordered by most recently active.
        """
        runs = runs if runs is not None else self.list_runs()
        grouped: dict[str, list[dict]] = {}
        for run in runs:
            grouped.setdefault(str(run.get("hypothesis_name") or "unknown"), []).append(run)

        experiments = []
        for hypothesis_name, group in grouped.items():
            sorted_group = sorted(group, key=lambda item: item.get("started_at") or "", reverse=True)
            
            # Compute cohort metrics for the UI dashboard
            active_runs = [run for run in sorted_group if run.get("analysis_active", True)]
            ready_runs = [run for run in sorted_group if run.get("analysis_ready", False)]
            latest = sorted_group[0] if sorted_group else {}
            protocol = latest.get("protocol") or {}
            
            experiments.append(
                {
                    "hypothesis_name": hypothesis_name,
                    "display_name": protocol.get("display_name") or hypothesis_name.replace("_", " ").title(),
                    "run_count": len(sorted_group),
                    "active_run_count": len(active_runs),
                    "inactive_run_count": len(sorted_group) - len(active_runs),
                    "ready_run_count": len(ready_runs),
                    "needs_review_run_count": len(sorted_group) - len(ready_runs),
                    "included_run_count": len(active_runs),
                    "last_started_at": latest.get("started_at"),
                    "aggregate_available": bool(active_runs),
                    "runs": sorted_group,
                }
            )
        return sorted(experiments, key=lambda item: item.get("last_started_at") or "", reverse=True)

    def resolve_existing_path(self, relative_path: str) -> Path:
        """
        Resolve a relative path string to a strictly existing local Path object.

        Parameters
        ----------
        relative_path : str
            The path relative to the data root.

        Returns
        -------
        Path
            The resolved absolute Path.

        Raises
        ------
        DataManagementError
            If the path does not exist.
        """
        return lexical_path(self._resolve_relative(relative_path))

    def text_preview(self, relative_path: str, *, max_bytes: int = PREVIEW_MAX_BYTES) -> dict:
        """
        Load a preview of a text file, safely handling encodings and truncating large files.

        Parameters
        ----------
        relative_path : str
            The path to the file relative to the data root.
        max_bytes : int, optional
            The maximum number of bytes to read before truncating. Defaults to 2MB.

        Returns
        -------
        dict
            A metadata dictionary containing the file content preview and stats.

        Raises
        ------
        DataManagementError
            If the file is not found, not a file, or appears to be binary.
        """
        target = self.resolve_existing_path(relative_path)
        if not target.is_file():
            raise DataManagementError("Only files can be previewed", status_code=400)
        if target.suffix.lower() not in PREVIEW_SUFFIXES:
            raise DataManagementError("File type is not allowed for text preview", status_code=400)
        if max_bytes <= 0:
            raise DataManagementError("Preview byte limit must be positive", status_code=500)

        with target.open("rb") as handle:
            preview_raw = handle.read(max_bytes + 1)
        truncated = len(preview_raw) > max_bytes
        preview_raw = preview_raw[:max_bytes]
        
        # Heuristic to reject obvious binary files by checking for null bytes in the header
        if b"\x00" in preview_raw[:4096]:
            raise DataManagementError("File does not look like a text artifact", status_code=400)
            
        try:
            content = preview_raw.decode("utf-8-sig")
            encoding = "utf-8"
        except UnicodeDecodeError:
            content = preview_raw.decode("utf-8", errors="replace")
            encoding = "utf-8-replacement"

        suffix = target.suffix.lower()
        if suffix == ".csv":
            kind = "csv"
        elif suffix == ".json":
            kind = "json"
        elif suffix in {".txt", ".log", ".md"}:
            kind = "text"
        else:
            kind = "text"

        return {
            "path": self._data_relative(target),
            "filename": target.name,
            "extension": suffix.lstrip("."),
            "kind": kind,
            "size_bytes": target.stat().st_size,
            "modified_at": datetime.fromtimestamp(target.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
            "encoding": encoding,
            "truncated": truncated,
            "max_bytes": max_bytes,
            "line_count": content.count("\n") + (1 if content else 0),
            "content": content,
        }

    def download(self, relative_path: str) -> DownloadArtifact:
        """
        Prepare a file or directory for HTTP download.
        Directories are dynamically compressed into ZIP archives.

        Parameters
        ----------
        relative_path : str
            The path to the file or directory.

        Returns
        -------
        DownloadArtifact
            An object containing the byte content, filename, and media type.
        """
        target = self.resolve_existing_path(relative_path)
        if target.is_file():
            return DownloadArtifact(
                path=target,
                filename=safe_response_filename(target.name),
                media_type="application/octet-stream",
            )

        if not target.is_dir():
            raise DataManagementError("Only files or directories can be downloaded", status_code=400)
        archive_path = private_zip_path()
        try:
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                stack = [target]
                while stack:
                    directory = stack.pop()
                    for path in sorted(directory.iterdir(), reverse=True):
                        relative = self._data_relative(path)
                        if is_link_or_reparse(path):
                            raise DataManagementError(
                                f"Directory archive contains a link or reparse point: {relative}",
                                status_code=400,
                            )
                        try:
                            authorized = authorize_operator_path(self.data_dir, relative)
                        except FileManagementPolicyError as exc:
                            raise DataManagementError(str(exc), status_code=exc.status_code) from exc
                        if authorized.is_dir():
                            stack.append(authorized)
                        elif authorized.is_file():
                            archive.write(authorized, relative)
            return DownloadArtifact(
                path=archive_path,
                filename=safe_response_filename(f"{target.name}.zip", fallback="data.zip"),
                media_type="application/zip",
                cleanup_after_response=True,
            )
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise

    def delete_run(self, hypothesis_name: str, run_id: str) -> dict:
        """
        Legacy soft-delete: disable the run from analysis without moving files.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.

        Returns
        -------
        dict
            A status dictionary acknowledging the deactivation.
        """
        result = self.set_run_analysis_active(
            hypothesis_name,
            run_id,
            active=False,
            note="Soft-deactivated through Data Management delete action.",
        )
        result["status"] = "inactive"
        result["soft_deleted"] = True
        result["message"] = "Run folder was kept on disk and removed from analysis aggregates."
        return result

    def move_run_to_bin(self, hypothesis_name: str, run_id: str) -> dict:
        """
        Safely move a run to the local trash bin, preserving its metadata for potential restore.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.

        Returns
        -------
        dict
            A status dictionary detailing the run's new location in the bin.

        Raises
        ------
        DataManagementError
            If the run cannot be found or is missing a manifest.
        """
        run_dir = self.run_dir(hypothesis_name, run_id)
        manifest_path = run_dir / "run_manifest.json"
        manifest = _read_json(manifest_path)
        if not manifest:
            raise DataManagementError("Run manifest not found", status_code=404)
        if manifest.get("schema_version") == "experiment1_run_manifest.v1":
            raise DataManagementError(
                "Experiment 1 simple-provenance attempts are permanent and cannot move to Bin",
                status_code=409,
            )

        core_manifest = _read_json(
            run_dir / "acquisition_core" / "acquisition_core_manifest.v1.json"
        )
        phase7_pending = core_manifest.get("schema_version") == "acquisition_core_manifest.v1"
        if phase7_pending:
            purpose = str(core_manifest.get("scientific_purpose") or "")
            lifecycle = _read_json(run_dir / "run_lifecycle.v1.json")
            if purpose not in {"PIPELINE_TEST", "TECHNICAL_VALIDATION", "TECHNICAL_PILOT"}:
                raise DataManagementError(
                    "Only pipeline-test or technical-validation Runs can be moved to Bin",
                    status_code=409,
                )
            if (
                lifecycle.get("state") != "awaiting_sd"
                or lifecycle.get("latest_bundle_revision_id")
            ):
                raise DataManagementError(
                    "Cataloged or finalized Runs cannot be moved to Bin",
                    status_code=409,
                )
            catalog = _read_json(
                self.data_dir / "library_metadata" / "phase7a1_bundle_catalog.v1.json"
            )
            if any(
                item.get("run_id") == run_id for item in catalog.get("entries", [])
            ):
                raise DataManagementError(
                    "Cataloged Runs cannot be moved to Bin",
                    status_code=409,
                )

        hypothesis = Path(hypothesis_name).name
        trash_parent = self._trash_root() / hypothesis
        trash_parent.mkdir(parents=True, exist_ok=True)
        
        # Ensure we don't overwrite a previous deleted run with the same ID
        destination = self._unique_directory(trash_parent / run_dir.name)
        trash_id = destination.name
        now = _now()
        
        # Snapshot the active state so we can restore it accurately later
        previous_active = _explicit_analysis_active(manifest)
        if previous_active is None:
            previous_active = bool(manifest.get("analysis_active", True))

        bin_meta = {
            "status": "in_bin",
            "deleted_at": now,
            "original_relative_path": self._data_relative(run_dir),
            "trash_relative_path": self._data_relative(destination),
            "trash_id": trash_id,
            "previous_analysis_active": bool(previous_active),
            "phase7a1_pending": bool(phase7_pending),
            "scientific_purpose": core_manifest.get("scientific_purpose"),
        }
        manifest["bin"] = bin_meta
        manifest["analysis_active"] = False
        dataset = manifest.setdefault("dataset", {})
        dataset["active_for_analysis"] = False
        dataset["updated_at"] = now
        dataset["operator_note"] = "Moved to Run Data Library bin."
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

        shutil.move(str(run_dir), str(destination))
        return {
            "status": "in_bin",
            "hypothesis_name": hypothesis,
            "run_id": manifest.get("run_id") or run_id,
            "trash_id": trash_id,
            "deleted_at": now,
            "relative_path": self._data_relative(destination),
        }

    def restore_bin_run(self, hypothesis_name: str, trash_id: str) -> dict:
        """
        Restore a run from the trash bin to its original active location.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        trash_id : str
            The identifier of the run in the trash.

        Returns
        -------
        dict
            A status dictionary detailing the restored location.

        Raises
        ------
        DataManagementError
            If the run is not found in the bin or if restoration conflicts with an existing run.
        """
        trash_dir = self._trash_run_dir(hypothesis_name, trash_id)
        manifest_path = trash_dir / "run_manifest.json"
        manifest = _read_json(manifest_path)
        if not manifest:
            raise DataManagementError("Bin run manifest not found", status_code=404)

        hypothesis = manifest.get("hypothesis_name") or Path(hypothesis_name).name
        run_id = manifest.get("run_id") or trash_dir.name
        bin_meta = manifest.get("bin") or {}

        # Phase 7 attempt folders must return to their exact nested acquisition
        # location. Legacy entries retain the historical flat-path fallback.
        original_relative = str(bin_meta.get("original_relative_path") or "")
        if original_relative:
            destination = self._resolve_relative(
                original_relative,
                require_exists=False,
            )
            if destination.name != Path(run_id).name:
                raise DataManagementError(
                    "Bin restoration path does not match the Run identity",
                    status_code=409,
                )
        else:
            destination = self._resolve_relative(
                f"{Path(hypothesis).name}/{Path(run_id).name}",
                require_exists=False,
            )
        if destination.exists():
            raise DataManagementError("Cannot restore: a run with this ID already exists", status_code=409)

        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(trash_dir), str(destination))
        
        # Reload manifest to strip out bin metadata and restore prior analysis state
        restored_manifest_path = destination / "run_manifest.json"
        restored_manifest = _read_json(restored_manifest_path)
        bin_meta = restored_manifest.pop("bin", {}) or {}
        
        previous_active = bin_meta.get("previous_analysis_active")
        if previous_active is not None:
            restored_manifest["analysis_active"] = bool(previous_active)
            restored_manifest.setdefault("dataset", {})["active_for_analysis"] = bool(previous_active)
            
        now = _now()
        dataset = restored_manifest.setdefault("dataset", {})
        dataset["updated_at"] = now
        dataset["restored_from_bin_at"] = now
        
        # Keep an audit trail of bin movements
        history = restored_manifest.setdefault("bin_history", [])
        history.append({**bin_meta, "restored_at": now})
        restored_manifest_path.write_text(json.dumps(restored_manifest, indent=2, sort_keys=True), encoding="utf-8")
        
        return {
            "status": "restored",
            "hypothesis_name": Path(hypothesis).name,
            "run_id": run_id,
            "relative_path": self._data_relative(destination),
            "restored_at": now,
        }

    def permanently_delete_bin_run(self, hypothesis_name: str, trash_id: str) -> dict:
        """
        Permanently remove a run directory from the filesystem.
        This action cannot be undone.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        trash_id : str
            The identifier of the run in the trash.

        Returns
        -------
        dict
            A status dictionary confirming deletion.
        """
        trash_dir = self._trash_run_dir(hypothesis_name, trash_id)
        manifest = _read_json(trash_dir / "run_manifest.json")
        run_id = manifest.get("run_id") or trash_dir.name
        relative_path = self._data_relative(trash_dir)

        core_manifest = _read_json(
            trash_dir / "acquisition_core" / "acquisition_core_manifest.v1.json"
        )
        if core_manifest:
            bin_meta = manifest.get("bin") or {}
            purpose = str(core_manifest.get("scientific_purpose") or "")
            if (
                bin_meta.get("phase7a1_pending") is not True
                or purpose not in {"PIPELINE_TEST", "TECHNICAL_VALIDATION", "TECHNICAL_PILOT"}
            ):
                raise DataManagementError(
                    "Only pending pipeline-test or technical-validation Runs can be deleted",
                    status_code=409,
                )
        
        # Destructively delete the entire run directory
        shutil.rmtree(trash_dir)
        
        return {
            "status": "deleted",
            "hypothesis_name": Path(hypothesis_name).name,
            "run_id": run_id,
            "trash_id": Path(trash_id).name,
            "relative_path": relative_path,
            "deleted_at": _now(),
        }

    def permanently_delete_all_removable_bin_runs(self) -> dict:
        """Delete every Bin entry explicitly eligible for permanent cleanup."""

        items = self.list_bin()
        deleted = []
        skipped = []
        for item in items:
            if item.get("can_delete_permanently") is not True:
                skipped.append({
                    "run_id": item.get("run_id"),
                    "reason": "protected_or_legacy_bin_entry",
                })
                continue
            try:
                deleted.append(
                    self.permanently_delete_bin_run(
                        str(item["hypothesis_name"]),
                        str(item["trash_id"]),
                    )
                )
            except DataManagementError as exc:
                skipped.append({
                    "run_id": item.get("run_id"),
                    "reason": str(exc),
                })
        return {
            "status": "complete",
            "deleted_count": len(deleted),
            "skipped_count": len(skipped),
            "deleted": deleted,
            "skipped": skipped,
            "completed_at": _now(),
        }


    def set_run_analysis_active(
        self,
        hypothesis_name: str,
        run_id: str,
        *,
        active: bool,
        note: Optional[str] = None,
    ) -> dict:
        """
        Toggle whether a run is included in downstream aggregated analysis.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.
        active : bool
            Whether to include or exclude the run.
        note : str, optional
            An optional operator note explaining the decision.

        Returns
        -------
        dict
            A status dictionary reflecting the updated state.

        Raises
        ------
        DataManagementError
            If attempting to activate a run that is missing required artifacts.
        """
        run_dir = self.run_dir(hypothesis_name, run_id)
        manifest_path = run_dir / "run_manifest.json"
        manifest = _read_json(manifest_path)
        if not manifest:
            raise DataManagementError("Run manifest not found", status_code=404)
            
        # Re-verify readiness before allowing activation
        input_status = _analysis_input_status(run_dir, manifest)
        artifacts = _run_artifacts(run_dir, manifest, input_status)
        analysis_readiness = _analysis_readiness(input_status, artifacts, manifest)
        analysis_ready = bool(analysis_readiness["ready"])
        
        if active and not analysis_ready:
            reason = "; ".join(analysis_readiness["blockers"]) or "not analysis-ready"
            raise DataManagementError(f"Run is not analysis-ready: {reason}", status_code=400)

        now = _now()
        manifest["analysis_active"] = bool(active)
        dataset = manifest.setdefault("dataset", {})
        dataset["active_for_analysis"] = bool(active)
        dataset["analysis_ready"] = analysis_ready
        dataset["analysis_blockers"] = analysis_readiness["blockers"]
        dataset["updated_at"] = now
        
        if "repetition_note" not in dataset:
            note_value = _repetition_note(manifest)
            if note_value is not None:
                dataset["repetition_note"] = note_value
                
        if note is not None:
            dataset["operator_note"] = str(note)
            
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        
        return {
            "status": "active" if active else "inactive",
            "hypothesis_name": hypothesis_name,
            "run_id": run_id,
            "analysis_active": bool(active),
            "dataset": dataset,
            "updated_at": now,
        }

    def run_dir(self, hypothesis_name: str, run_id: str) -> Path:
        """
        Safely resolve a run directory and ensure it actually exists as a valid run.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.

        Returns
        -------
        Path
            The resolved absolute Path.

        Raises
        ------
        DataManagementError
            If the directory or run manifest is missing.
        """
        hypothesis = Path(hypothesis_name).name
        run = Path(run_id).name
        # Resolve the legacy location without requiring it to exist so Phase 7A1
        # nested attempt directories can be discovered below.
        run_dir = self._resolve_relative(
            f"{hypothesis}/{run}",
            require_exists=False,
        )
        if (run_dir / "run_manifest.json").exists():
            return run_dir
        phase7_matches = [
            path.resolve(strict=False)
            for path in self.data_dir.glob(
                f"acquisition/experiment1.v1/*/run-*/attempts/{run}"
            )
            if path.is_dir() and path.name == run and (path / "run_manifest.json").is_file()
        ]
        simple_matches = [
            path.parent.resolve(strict=False)
            for path in self.data_dir.glob(
                f"experiment1/**/{run}/attempt_*/run_manifest.json"
            )
            if path.is_file()
        ]
        if len(simple_matches) == 1:
            simple_run = simple_matches[0]
            if self.data_dir not in simple_run.parents:
                raise DataManagementError("Run path escapes data root", status_code=403)
            return simple_run
        if len(simple_matches) > 1:
            raise DataManagementError(
                "Run ID identifies multiple permanent attempts; no implicit attempt selection is allowed",
                status_code=409,
            )
        if len(phase7_matches) != 1:
            raise DataManagementError("Run not found", status_code=404)
        phase7_run = phase7_matches[0]
        if self.data_dir not in phase7_run.parents:
            raise DataManagementError("Run path escapes data root", status_code=403)
        return phase7_run

    def sd_status(self, hypothesis_name: str, run_id: str) -> dict:
        """
        Fetch the current metadata for SD card transfer and processing.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.

        Returns
        -------
        dict
            A status dictionary reflecting SD card synchronization.
        """
        run_dir = self.run_dir(hypothesis_name, run_id)
        manifest = _read_json(run_dir / "run_manifest.json")
        return {
            "hypothesis_name": hypothesis_name,
            "run_id": run_id,
            "sd_card": manifest.get("sd_card") or {},
            "transfer_status": (manifest.get("sd_card") or {}).get("transfer_status"),
        }

    def screenshots(self, hypothesis_name: str, run_id: str) -> dict:
        """
        List the headset screengrabs captured during a run, with validation.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.

        Returns
        -------
        dict
            ``{"hypothesis_name": ..., "run_id": ..., "screenshots": [...]}``
            where each entry carries a data-tree-relative ``image_path`` usable
            with ``GET /api/data/image?path=...`` and a ``validation`` block.
        """
        run_dir = self.run_dir(hypothesis_name, run_id)
        manifest = _read_json(run_dir / "run_manifest.json")
        entries = manifest.get("screenshots") or []
        prefix = self._data_relative(run_dir)
        screenshots = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            filename = entry.get("filename")
            image_path = f"{prefix}/screenshots/{filename}" if filename else None
            screenshots.append({
                "sequence_index": entry.get("sequence_index"),
                "label": entry.get("label"),
                "condition": entry.get("condition"),
                "visual_state": entry.get("visual_state"),
                "refresh_rate_hz": entry.get("refresh_rate_hz"),
                "lsl_timestamp": entry.get("lsl_timestamp"),
                "synthetic": bool(entry.get("synthetic")),
                "filename": filename,
                "path": entry.get("path"),
                "image_path": image_path,
                "validation": entry.get("validation") or {},
                "write_failed": entry.get("write_failed"),
            })
        screenshots.sort(
            key=lambda item: (
                item.get("sequence_index") if item.get("sequence_index") is not None else -1,
                item.get("lsl_timestamp") or 0.0,
            )
        )
        passed = sum(
            1 for item in screenshots
            if (item.get("validation") or {}).get("passed") and screenshot_file_saved(item)
        )
        return {
            "hypothesis_name": hypothesis_name,
            "run_id": run_id,
            "count": len(screenshots),
            "passed": passed,
            "failed": len(screenshots) - passed,
            "screenshots": screenshots,
        }

    def attach_sd_upload(
        self,
        hypothesis_name: str,
        run_id: str,
        *,
        filename: str,
        content: bytes,
    ) -> dict:
        """
        Save a manually uploaded SD card file and attach it to the run pipeline.

        Parameters
        ----------
        hypothesis_name : str
            The name of the hypothesis.
        run_id : str
            The identifier of the run.
        filename : str
            The client-provided filename.
        content : bytes
            The raw byte content of the file.

        Returns
        -------
        dict
            A transfer_status dictionary detailing the attachment.
        """
        run_dir = self.run_dir(hypothesis_name, run_id)
        if is_simple_run_manifest(run_dir):
            raise DataManagementError(
                "Current Experiment-1 Runs must use the canonical Phase 4B SD finalization endpoint; legacy /sd/upload is not permitted",
                status_code=409,
            )
        # (review S2) a Run of an ended campaign takes no card file. Same rule as the
        # drop-zone scan (fail closed); raises CampaignClosedError before anything is written.
        CampaignClosureReader(self.data_dir).refuse_if_closed(run_dir)
        # a full card file is refused before anything is
        # written into the Run (raises CardFileFullError, logged at ERROR).
        full = inspect_card_file_full_bytes(content, name=_safe_filename(filename))
        if full is not None:
            logging.getLogger("eeg-vr-emi.data").error("%s", full.message())
            raise CardFileFullError(full)
        # the file name the board reported must match, checked on the
        # uploaded name BEFORE anything is written into the Run.
        check_board_filename(run_dir, _safe_filename(filename))
        sd_dir = run_dir / "sd_card"
        sd_dir.mkdir(parents=True, exist_ok=True)
        
        # Ensure we don't destructively overwrite an existing SD file
        destination = self._unique_destination(sd_dir / _safe_filename(filename))
        atomic_write_new_bytes(destination, content)

        # Triggers pipeline tasks like epoch alignment and marking
        attached = attach_sd_file_to_run(
            run_dir, destination, provenance="manual_upload", offered_name=_safe_filename(filename)
        )
        status = {
            "status": "complete",
            "phase": "manual_upload",
            "provenance": "manual_upload",
            "raw_file": attached["raw_file"],
            "parsed_file": attached.get("parsed_file"),
            "marked_file": attached.get("marked_file"),
            "marker_alignment": attached.get("marker_alignment"),
            "size_bytes": attached["size_bytes"],
            "completed_at": _now(),
        }
        
        ProtocolRunManager._update_manifest_file(run_dir, {"sd_card": {"transfer_status": status, "transfer": "complete"}})
        _write_sd_status(run_dir, status)
        return status

    def _resolve_relative(
        self,
        relative_path: str,
        *,
        allow_root: bool = False,
        require_exists: bool = True,
    ) -> Path:
        """
        Safely resolve a relative path to ensure it remains inside the data root.

        Parameters
        ----------
        relative_path : str
            The requested relative path.

        Returns
        -------
        Path
            The resolved absolute Path inside the data directory.

        Raises
        ------
        DataManagementError
            If the path attempts directory traversal escaping the root.
        """
        try:
            return authorize_operator_path(
                self.data_dir,
                relative_path,
                allow_root=allow_root,
                require_exists=require_exists,
            )
        except FileManagementPolicyError as exc:
            raise DataManagementError(str(exc), status_code=exc.status_code) from exc

    def _trash_root(self) -> Path:
        """
        Get the root directory for deleted files.

        Returns
        -------
        Path
            The local trash root directory.
        """
        return self.data_dir / "_trash"

    def _trash_run_dir(self, hypothesis_name: str, trash_id: str) -> Path:
        """
        Safely resolve the location of a deleted run in the trash bin.

        Parameters
        ----------
        hypothesis_name : str
            The hypothesis name.
        trash_id : str
            The identifier assigned when moved to the bin.

        Returns
        -------
        Path
            The absolute path to the deleted run directory.

        Raises
        ------
        DataManagementError
            If the path escapes the trash root or the run is missing.
        """
        hypothesis = Path(hypothesis_name).name
        trash = Path(trash_id).name
        if not hypothesis or not trash:
            raise DataManagementError("Bin run path is required", status_code=400)
            
        root = self._trash_root().resolve(strict=False)
        candidate = (self._trash_root() / hypothesis / trash).resolve(strict=False)
        
        if root != candidate and root not in candidate.parents:
            raise DataManagementError("Path escapes the bin directory", status_code=400)
        if not (candidate / "run_manifest.json").exists():
            raise DataManagementError("Bin run not found", status_code=404)
            
        return candidate

    @staticmethod
    def _unique_directory(path: Path) -> Path:
        """
        Find a unique unused directory path by appending an incrementing suffix.

        Parameters
        ----------
        path : Path
            The initial desired directory path.

        Returns
        -------
        Path
            A path guaranteed not to exist yet.
        """
        if not path.exists():
            return path
        counter = 2
        while True:
            candidate = path.with_name(f"{path.name}_{counter}")
            if not candidate.exists():
                return candidate
            counter += 1
    @staticmethod
    def _unique_destination(path: Path) -> Path:
        """
        Find a unique unused file path by appending a suffix before the extension.

        Parameters
        ----------
        path : Path
            The initial desired file path.

        Returns
        -------
        Path
            A file path guaranteed not to exist yet.
        """
        if not path.exists():
            return path
        counter = 2
        while True:
            candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
            if not candidate.exists():
                return candidate
            counter += 1
