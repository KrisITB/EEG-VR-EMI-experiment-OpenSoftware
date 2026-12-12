"""Catalog-only Data Library projection for supported Phase 7A1/7A2 data."""

from __future__ import annotations

import json
from pathlib import Path

from eeg import data_library_archive, sd_problem
from eeg.research_provenance import ResearchProvenanceError, ResearchProvenanceStore

from .contracts import RunExtractionConfig
from .ordinary import ORDINARY_EXTRACTION_FILENAME, ORDINARY_EXTRACTION_SCHEMA

_SD_PENDING_DISPOSITIONS = frozenset({"reserved", "recording", "acquisition_complete"})
_HARDWARE_PURPOSES = frozenset({"TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"})

#: Audit A rows 3/4 (pm144): the one extraction label the page and every builder use (the
#: backend default), and the schema the ordinary extractor really writes. The page sends this
#: label (``data_library.js``); a different label or an older schema is not this extraction.
LIBRARY_EXTRACTION_CONFIG_ID = RunExtractionConfig().effective_extraction_config_id

#: Audit B row m1: no Main operational QC runs for a technical-validation Run
#: (``finalize_main_operational_qc`` writes ``qc.json`` for MAIN_EXPERIMENT only), so its row says
#: so instead of "QC required" (which read as a job pending forever).
_NO_MAIN_QC_TEXT = {"TECHNICAL_VALIDATION": "No Main QC for a technical-validation Run"}


def _raw_checksum_status(raw_files: list, extraction: dict, extracted: bool) -> tuple[str, bool]:
    """Audit B row M6: what is actually known about the raw checksums, from files on disk.

    The listing never re-hashes raw files (they are large and the page refreshes often). The
    extractor verifies every raw file's size and SHA-256 (``verify_raw_inventory``) and saves the
    checksums it verified; when those equal the Run manifest's inventory the row says so.
    Otherwise the checksums are only recorded (written at capture), never claimed verified."""

    inventory = [
        {key: item.get(key) for key in ("relative_path", "byte_size", "sha256")}
        for item in raw_files or []
    ]
    if not inventory:
        return "none recorded", False
    if extracted:
        if (extraction.get("source") or {}).get("raw_checksums") == inventory:
            return "verified at extraction", True
        return "differs from the extraction", False
    return "recorded, not re-checked here", False


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def run_own_times(attempt: Path, metadata: dict) -> tuple:
    """(started_at, stopped_at) of the Run itself: the recorder's own start and stop of the Run
    (``run_parameters.json``), else the manifest's own start and ``completed_at`` (set when acquisition
    ended). Never ``updated_at``: that moves with every later write (SD attach, QC, extraction), which made a
    48-minute Run read as hours long."""

    for candidate in (
        attempt / "raw" / "host_events" / "run_parameters.json",
        attempt / "run_parameters.json",
    ):
        params = _read_json(candidate)
        if params.get("started_at") and params.get("stopped_at"):
            return params["started_at"], params["stopped_at"]
    return metadata.get("started_at"), metadata.get("completed_at")


def is_hardware_record(attempt: Path, purpose: str) -> bool:
    """True for a technical-validation (or Main) Run recorded on the real board; false for synthetic,
    rehearsal and pipeline-test records (the recorder's own ``sources.lsl.source`` says which)."""

    if purpose not in _HARDWARE_PURPOSES:
        return False
    for candidate in (
        attempt / "raw" / "host_events" / "run_parameters.json",
        attempt / "run_parameters.json",
    ):
        params = _read_json(candidate)
        if params:
            inner = params.get("parameters") if isinstance(params.get("parameters"), dict) else params
            # The recorder's own layout (real Runs): ``parameters.eeg_selected_mode`` / ``vr_selected_mode`` are
            # "real", ``use_emulators`` is false and ``operator_mode.emulated_data`` is false.
            if "eeg_selected_mode" in inner or "vr_selected_mode" in inner:
                return (
                    inner.get("eeg_selected_mode") == "real"
                    and inner.get("vr_selected_mode") == "real"
                    and not inner.get("use_emulators")
                    and not (inner.get("operator_mode") or {}).get("emulated_data")
                )
            source = ((params.get("sources") or {}).get("lsl") or {}).get("source")
            return source == "hardware" and not (params.get("config") or {}).get("use_emulators")
    return False


#: pm116: ``select_final_attempts`` exclusions that do NOT mean "set aside": the attempt is still being
#: recorded, or its record cannot be read yet. They stay in the campaign's main list.
_NOT_SET_ASIDE = frozenset({"in_progress", "unreadable"})


def campaign_attempt_selection(data_root, campaign_id: str) -> dict:
    """pm116: ``{(run folder, attempt folder): {"selection": "final"|"set_aside", "reason_code", "reason"}}``
    for one technical-validation campaign. The single source is the export's own selection,
    :func:`eeg.research_export.bids_selection.select_final_attempts` (final = the attempts the export takes;
    excluded = superseded by a pair restart or re-record, aborted, replaced). Read-only; no card file is read.
    """

    from eeg.research_export.bids_selection import select_final_attempts

    selection = select_final_attempts(data_root, str(campaign_id))
    marks: dict = {}
    for entry in selection.get("final") or []:
        marks[(str(entry["run_id"]), str(entry["attempt_id"]))] = {"selection": "final"}
    for entry in selection.get("excluded") or []:
        if entry.get("reason_code") in _NOT_SET_ASIDE:
            continue
        marks[(str(entry["run_id"]), str(entry["attempt_id"]))] = {
            "selection": "set_aside",
            "reason_code": entry.get("reason_code"),
            "reason": entry.get("reason_text") or entry.get("reason_code"),
        }
    return marks


def annotate_campaign_selection(data_root, rows: list[dict]) -> list[dict]:
    """Add ``campaign_selection`` ("final" / "set_aside" / None) and ``set_aside_reason`` to every
    technical-validation row, in place (one selection read per campaign)."""

    cache: dict = {}
    for row in rows:
        row.setdefault("campaign_selection", None)
        row.setdefault("set_aside_reason", None)
        campaign = row.get("campaign_id")
        folder = row.get("_attempt_folder")
        if row.get("scientific_purpose") != "TECHNICAL_VALIDATION" or not campaign or not folder:
            continue
        if campaign not in cache:
            try:
                cache[campaign] = campaign_attempt_selection(data_root, str(campaign))
            except Exception:  # noqa: BLE001 - no selection: the row stays in the main list
                cache[campaign] = {}
        mark = cache[campaign].get(tuple(folder))
        if mark:
            row["campaign_selection"] = mark["selection"]
            row["set_aside_reason"] = mark.get("reason")
    for row in rows:
        row.pop("_attempt_folder", None)
    return rows


def _attempt_number(attempt_id) -> int:
    digits = "".join(ch for ch in str(attempt_id or "") if ch.isdigit())
    return int(digits) if digits else 0


def annotate_attempt_ranks(rows: list[dict]) -> list[dict]:
    """Add ``attempt_in_campaign`` / ``attempts_in_campaign`` to every row, in place, in one pass.

    The attempt folders (``run_00N/attempt_NN``) are shared by all campaigns, so ``attempt_41`` says little;
    the rank is the 1-based position of the attempt among the attempts of the same Run slot within the same
    campaign, ordered by attempt number. Both are None when the campaign is unknown."""

    groups: dict = {}
    for row in rows:
        campaign = row.get("campaign_id")
        if campaign:
            groups.setdefault((str(campaign), str(row.get("run_id"))), []).append(row)
        else:
            row["attempt_in_campaign"] = None
            row["attempts_in_campaign"] = None
    for members in groups.values():
        members.sort(key=lambda r: (_attempt_number(r.get("attempt_id")), str(r.get("attempt_id"))))
        for rank, row in enumerate(members, start=1):
            row["attempt_in_campaign"] = rank
            row["attempts_in_campaign"] = len(members)
    return rows


class ExtractionLibraryService:
    def __init__(self, data_root: str | Path = "data", dropzone_dir: str | Path | None = None) -> None:
        self.data_root = Path(data_root).resolve(strict=False)
        self.dropzone_dir = Path(dropzone_dir) if dropzone_dir is not None else self.data_root / "sd_dropzone"

    def _sd_state_label(self, *, has_sd: bool, disposition: str, expected: str | None) -> str:
        """Plain label of the card-file state (read-only; the drop zone is only listed)."""

        if has_sd:
            return "SD attached"
        if disposition == "aborted":
            # B: an aborted attempt never produced a card file; a same-named file in the drop zone is another night's.
            return "Aborted: no card file expected"
        if sd_problem.rejected_record_for(self.dropzone_dir, expected) is not None:
            return "SD rejected: full"
        if disposition in _SD_PENDING_DISPOSITIONS:
            return "SD pending"
        if expected and self.dropzone_dir.is_dir():
            wanted = expected.casefold()
            if any(p.is_file() and p.name.casefold() == wanted for p in self.dropzone_dir.iterdir()):
                return "SD pending"  # the file is in the drop zone, waiting to be imported
        return "SD missing"

    def list_runs(self) -> list[dict]:
        runs = self._ordinary_runs()
        return sorted(
            runs,
            key=lambda item: (
                str(item.get("started_at") or ""),
                str(item.get("run_id") or ""),
                str(item.get("bundle_revision_id") or ""),
            ),
            reverse=True,
        )

    def _ordinary_runs(self) -> list[dict]:
        """Project explicit ordinary attempts without consulting legacy registries."""

        store = ResearchProvenanceStore(self.data_root)
        archived = data_library_archive.archived_ids(self.data_root)
        patterns = (
            "main/run_*/attempt_*",
            "technical_validation/*/run_*/attempt_*",
            "pipeline_test/*/run_*/attempt_*",
        )
        rows = []
        for pattern in patterns:
            for attempt in sorted(store.root.glob(pattern)):
                if not attempt.is_dir():
                    continue
                try:
                    manifest = store.load(attempt)
                except (OSError, ResearchProvenanceError) as exc:
                    rows.append(self._invalid_ordinary_run(store, attempt, exc))
                    continue
                identity = manifest["scientific_identity"]
                metadata = manifest["operational_metadata"]
                extraction_path = (
                    attempt / "derived" / "extraction" / LIBRARY_EXTRACTION_CONFIG_ID
                    / ORDINARY_EXTRACTION_FILENAME
                )
                extraction = {}
                if extraction_path.is_file():
                    try:
                        extraction = json.loads(extraction_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        extraction = {}
                qc = {}
                try:
                    qc = json.loads((attempt / "qc.json").read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
                passed = qc.get("overall_status") == "passed"
                extracted = extraction.get("schema_version") == ORDINARY_EXTRACTION_SCHEMA
                no_main_qc = None if qc else _NO_MAIN_QC_TEXT.get(identity["purpose"])
                raw_checksum_status, raw_verified = _raw_checksum_status(
                    metadata.get("raw_files") or [], extraction, extracted
                )
                raw_roles = {
                    item.get("role") for item in metadata.get("raw_files") or []
                }
                # P22: read-only display fields from files already on disk.
                expected_card_filename = None
                try:
                    session_record = json.loads(
                        (attempt / "derived" / "sd_session_record.v1.json").read_text(encoding="utf-8")
                    )
                    name = session_record.get("board_reported_filename")
                    if isinstance(name, str) and name.strip():
                        expected_card_filename = name.strip()
                except (OSError, json.JSONDecodeError, AttributeError):
                    pass
                snapshot = metadata.get("purpose_snapshot")
                campaign_id = (
                    metadata.get("semantic_campaign_id")
                    or metadata.get("campaign_id")
                    or (snapshot.get("campaign_id") if isinstance(snapshot, dict) else None)
                )
                started_at, stopped_at = run_own_times(attempt, metadata)
                disposition = str(metadata.get("disposition") or "unknown")
                rows.append({
                    "run_id": identity["run_id"],
                    "attempt_id": identity["attempt_id"],
                    "attempt_key": identity.get("attempt_key"),
                    "_attempt_folder": (attempt.parent.name, attempt.name),
                    "reversal_pair_id": identity.get("reversal_pair_id"),
                    "pair_generation": identity.get("pair_generation"),
                    "reversal_role": identity.get("reversal_role"),
                    "hypothesis_name": "experiment1.v1",
                    "scientific_purpose": identity["purpose"],
                    "campaign_id": campaign_id,
                    "expected_card_filename": expected_card_filename,
                    "provenance_format": "ordinary",
                    "relative_path": attempt.relative_to(self.data_root).as_posix(),
                    "started_at": started_at,
                    "stopped_at": stopped_at,
                    "status": disposition,
                    "is_hardware_record": is_hardware_record(attempt, identity["purpose"]),
                    "archived": bool(campaign_id) and str(campaign_id) in archived,
                    "sd_state_label": self._sd_state_label(
                        has_sd="sd" in raw_roles, disposition=disposition.lower(), expected=expected_card_filename
                    ),
                    "valid": True,
                    "verified": raw_verified,
                    "selectable": True,
                    "raw_checksum_status": raw_checksum_status,
                    "qc_status": "passed" if passed else (no_main_qc or "required"),
                    "effective_sd_status": "converted" if "sd" in raw_roles else "missing",
                    "can_move_to_bin": False,
                    "bundle_ref": None,
                    "extraction_status": {
                        "state": "extracted" if extracted else (
                            "ready" if passed else ("no_main_qc" if no_main_qc else "qc_required")
                        ),
                        "can_extract": passed and not extracted,
                        "extraction_id": extraction.get("extraction_id"),
                        "outcome": "created" if extracted else None,
                        "completeness": None,
                        "message": None if passed else (
                            no_main_qc or "QC must pass before ordinary extraction."
                        ),
                    },
                    "analysis_stage": {
                        "available": identity["purpose"] == "MAIN_EXPERIMENT",
                        "message": "Analysis uses the complete accepted-attempt dataset.",
                    },
                    "report_stage": {
                        "available": False,
                        "message": "Reporting requires an ordinary analysis ID.",
                    },
                    "artifacts": [],
                })
        annotate_attempt_ranks(rows)
        annotate_campaign_selection(self.data_root, rows)
        return rows

    def _invalid_ordinary_run(
        self,
        store: ResearchProvenanceStore,
        attempt: Path,
        exc: Exception,
    ) -> dict:
        relative = attempt.relative_to(store.root)
        purpose_root = relative.parts[0] if relative.parts else "unknown"
        purpose = {
            "main": "MAIN_EXPERIMENT",
            "technical_validation": "TECHNICAL_VALIDATION",
            "pipeline_test": "PIPELINE_TEST",
        }.get(purpose_root, "UNKNOWN")
        return {
            "run_id": attempt.parent.name,
            "attempt_id": attempt.name,
            "hypothesis_name": "experiment1.v1",
            "scientific_purpose": purpose,
            "provenance_format": "ordinary",
            "relative_path": attempt.relative_to(self.data_root).as_posix(),
            "started_at": None,
            "stopped_at": None,
            "campaign_id": None,
            "is_hardware_record": False,
            "archived": False,
            "sd_state_label": "SD missing",
            "status": "invalid",
            "valid": False,
            "verified": False,
            "selectable": False,
            "reason_code": "run_manifest_invalid",
            "message": str(exc),
            "raw_checksum_status": "invalid",
            "qc_status": "invalid",
            "effective_sd_status": "invalid",
            "can_move_to_bin": False,
            "bundle_ref": None,
            "extraction_status": {
                "state": "invalid",
                "can_extract": False,
                "extraction_id": None,
                "outcome": None,
                "completeness": None,
                "message": "Invalid/corrupt current record; extraction is blocked.",
            },
            "analysis_stage": {
                "available": False,
                "message": "Invalid/corrupt current record; analysis is blocked.",
            },
            "report_stage": {
                "available": False,
                "message": "Invalid/corrupt current record; reporting is blocked.",
            },
            "artifacts": [],
        }

    def list_experiments(self, runs: list[dict]) -> list[dict]:
        return [{
            "hypothesis_name": "experiment1.v1",
            "display_name": "Experiment 1 persisted Run lifecycle",
            "run_count": len(runs),
            "extracted_run_count": sum(
                run["extraction_status"]["state"] == "extracted" for run in runs
            ),
            "pending_extraction_count": sum(
                run.get("valid") is not False
                and run["extraction_status"].get("can_extract") is True
                and run["extraction_status"]["state"] != "extracted"
                for run in runs
            ),
            "awaiting_sd_count": sum(
                run["extraction_status"]["state"] == "awaiting_sd" for run in runs
            ),
            "invalid_run_count": sum(run.get("valid") is False for run in runs),
            "experiment_extractions": [],
            "runs": runs,
        }] if runs else []
