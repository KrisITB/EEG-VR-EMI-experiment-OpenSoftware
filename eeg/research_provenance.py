"""Ordinary, human-readable provenance for new Experiment 1 attempts.

This module is deliberately independent of the historical seal and registry
stack.  Historical artifacts remain readable through their existing modules;
new attempts are allocated, updated, checked, and accepted here.
"""

from __future__ import annotations

try:  # POSIX only; the Windows checkout (no hardware) has no fcntl
    import fcntl
except ImportError:  # pragma: no cover - exercised only on Windows
    fcntl = None
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from eeg import main_test_mode

from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import (
    always_full_rehash,
    canonical_json_sha256,
    current_call_memo,
    file_identity_or_none,
    file_sha256,
    file_sha256_for_read,
    file_sha256_once,
    full_rehash_forced,
    reads_trust_unchanged,
    trusting_unchanged_files_for_write_guard,
)
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.contracts.registry_lock import registry_write_lock
from eeg.run_count import main_slot_pool_count
from eeg.pair_rerecord import (
    ANALYSIS_STARTED_FILENAME,
    PAIR_INTERRUPTED_REASON,
    SD_FILE_UNUSABLE_REASON,
    AnalysisStartedError,
    AnalysisStartGuard,
)


RUN_MANIFEST_SCHEMA = "experiment1_run_manifest.v1"
QC_SCHEMA = "experiment1_qc.v1"
ACCEPTED_ATTEMPTS_SCHEMA = "experiment1_accepted_attempts.v1"
PAIR_STATE_SCHEMA = "experiment1.accepted_pair_state.v1"
PENDING_PAIR_ACCEPTANCE_SCHEMA = "experiment1.pending_pair_acceptance.v1"
ACCEPTED_PAIR_SCHEMA = "experiment1.accepted_pair.v1"
FINAL_TECHNICAL_INVALIDITY_SCHEMA = "experiment1.final_technical_invalidity.v1"
EXPECTED_CHANNELS = [f"CH{index}" for index in range(1, 17)]
EXPECTED_SAMPLE_RATES = {"wireless": 125, "sd": 250}
RETRYABLE_DISPOSITIONS = frozenset({"aborted", "excluded", "qc_failed", "not_evaluable"})
logger = logging.getLogger(__name__)

FINAL_DISPOSITIONS = frozenset({"accepted", "excluded", "aborted"})
_ATTEMPT_ID_PATTERN = re.compile(r"attempt_([0-9]+)\Z")
_PAIR_ROLES = frozenset({"odd_primary", "even_session_reversal"})
_NON_QC_FINALITY_REASONS = frozenset({
    "required_technical_evidence_irrecoverable",
    "frozen_preregistration_technical_rejection",
    # a stream-loss/link-loss stop during Run
    # collection supersedes the affected pair generation the same way a QC
    # failure does (D16_DESIGN_TO_CODE_PLAN_2026-09-08.md §3/§4). This is an
    # additional reason class, not a replacement for the two above.
    "stream_loss_detected",
})
# FR-01: a member's failed boundary contact scan supersedes the whole pair
# generation (same effect as a QC failure); see
# ``ResearchProvenanceStore.supersede_pair_generation_for_boundary_failure``.
BOUNDARY_CONTACT_FINALITY_REASON = "boundary_contact_scan_failed"
# the operator's "SD file missing or unusable" button supersedes the pair generation the
# same way; the reason text and operator are kept in the content-addressed evidence it cites.
SD_FILE_UNUSABLE_FINALITY_REASON = SD_FILE_UNUSABLE_REASON
# the operator interruption rule: a pair interrupted between the end of its first Run and
# the end of its second Run is superseded by the system and recorded again; see ``eeg.pair_rerecord``.
PAIR_INTERRUPTED_FINALITY_REASON = PAIR_INTERRUPTED_REASON
_ACCEPTANCE_MEMBER_KEYS = frozenset({
    "attempt_id", "attempt_key", "run_id", "formal_run_number",
    "reversal_pair_id", "pair_generation", "reversal_role",
    "pair_acceptance_key", "qc_ref", "qc_evidence_digest",
    "run_manifest_ref", "run_manifest_sha256", "raw_checksums",
    "operator_identity", "reason", "required_authorities",
    "scientifically_usable", "acceptance_evidence_digest",
})
_SCIENTIFIC_OUTPUT_KEY_TOKENS = (
    "eeg_sample", "sample_values", "condition_effect", "effect_size",
    "hypothesis_outcome", "p_value", "scientific_output", "analysis_payload",
)


class ResearchProvenanceError(RuntimeError):
    """A new-format provenance contract failed closed."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def human_run_id(run_number: int) -> str:
    number = int(run_number)
    if not 1 <= number <= 24:
        raise ResearchProvenanceError("Experiment 1 Run number must be in 1..24")
    return f"run_{number:03d}"


def human_attempt_id(attempt_number: int) -> str:
    number = int(attempt_number)
    if number < 1:
        raise ResearchProvenanceError("Attempt number must be positive")
    return f"attempt_{number:02d}"


def parse_attempt_id(value: str) -> int:
    """Return the positive number from one canonical ordinary attempt ID."""

    text = str(value)
    match = _ATTEMPT_ID_PATTERN.fullmatch(text)
    if match is None:
        raise ResearchProvenanceError("Attempt ID must match attempt_[0-9]+ exactly")
    number = int(match.group(1))
    if number < 1 or human_attempt_id(number) != text:
        raise ResearchProvenanceError("Attempt ID is not canonical")
    return number


def attempt_key(run_number: int, attempt_number: int) -> str:
    return f"{human_run_id(run_number)}_{human_attempt_id(attempt_number)}"


class AnalysisStartedProvenanceError(ResearchProvenanceError):
    """A supersession refused because the first statistical analysis run exists."""

    reason_code = "analysis_already_started"


def _pair_key(pair_id: str, generation: int) -> str:
    return f"{pair_id}::g{int(generation)}"


def same_folder(left: Path, right: Path) -> bool:
    """Whether two spellings (relative or absolute) name one folder."""

    return left.resolve(strict=False) == right.resolve(strict=False)


def _pair_identity(manifest: dict) -> dict:
    try:
        identity = manifest["scientific_identity"]
        run_number = int(identity["formal_run_number"])
        pair_id = str(identity["reversal_pair_id"])
        role = str(identity["reversal_role"])
        generation = int(identity["pair_generation"])
        if not pair_id or generation < 1 or role not in _PAIR_ROLES:
            raise ResearchProvenanceError("Attempt pair identity is invalid")
        expected_role = "odd_primary" if run_number % 2 else "even_session_reversal"
        if role != expected_role:
            raise ResearchProvenanceError("Attempt pair role contradicts its formal slot")
        partner_run = run_number + 1 if run_number % 2 else run_number - 1
        return {
            "reversal_pair_id": pair_id,
            "pair_generation": generation,
            "reversal_role": role,
            "formal_run_number": run_number,
            "partner_formal_run_number": partner_run,
            "attempt_key": str(identity["attempt_key"]),
            "attempt_id": str(identity["attempt_id"]),
            "run_id": str(identity["run_id"]),
        }
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ResearchProvenanceError):
            raise
        raise ResearchProvenanceError("Attempt pair identity is absent or malformed") from exc


def _reject_scientific_output(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_").replace(" ", "_")
            if any(token in normalized for token in _SCIENTIFIC_OUTPUT_KEY_TOKENS):
                raise ResearchProvenanceError(
                    "Scientific-output content is prohibited from pair provenance"
                )
            _reject_scientific_output(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_scientific_output(item)


def is_simple_run_manifest(path: str | Path) -> bool:
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "run_manifest.json"
    try:
        value = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return value.get("schema_version") == RUN_MANIFEST_SCHEMA


def _software_version() -> str:
    """Audit A row 15 (pm144): the Run record's software version is the runtime fingerprint the
    process runs (``eeg.runtime_fingerprint``, D-67), not a constant development-wave label.
    Computed once per process; ``not_recorded`` when git cannot answer."""

    from eeg.runtime_fingerprint import cached_runtime_fingerprint

    return "runtime_fingerprint:" + cached_runtime_fingerprint(Path(__file__).resolve().parents[1]).fingerprint


def _git_state() -> tuple[str, bool]:
    root = Path(__file__).resolve().parents[1]
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=True,
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=root,
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        return commit, not bool(dirty)
    except (OSError, subprocess.SubprocessError):
        return "not_recorded", False


def _purpose_root(root: Path, purpose: AcquisitionPurpose, *, context_id: str | None) -> Path:
    if purpose is AcquisitionPurpose.MAIN_EXPERIMENT:
        return root / "main"
    context = str(context_id or "unassigned").strip()
    if not context or Path(context).name != context:
        raise ResearchProvenanceError("Non-Main provenance requires one safe workflow/campaign ID")
    if purpose is AcquisitionPurpose.TECHNICAL_VALIDATION:
        return root / "technical_validation" / context
    return root / "pipeline_test" / context


def _checked_semantic_campaign_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or "\0" in text:
        raise ResearchProvenanceError("semantic_campaign_id must be a nonempty text without NUL")
    return text


def _manifest_state(manifest: dict, attempt_dir: Path) -> dict:
    identity = manifest["scientific_identity"]
    metadata = manifest["operational_metadata"]
    disposition = str(metadata["disposition"])
    status = {
        "reserved": "RESERVED",
        "recording": "RECORDING",
        "acquisition_complete": "ACQUISITION_COMPLETE",
        "awaiting_sd": "AWAITING_SD",
        "sd_attached": "SD_ATTACHED",
        "qc_running": "QC_RUNNING",
        "qc_passed": "QC_PASSED",
        "qc_failed": "QC_FAILED",
        "not_evaluable": "QC_NOT_EVALUABLE",
        "accepted": "ACCEPTED",
        "excluded": "REJECTED",
        "aborted": "ABORTED",
    }.get(disposition, disposition.upper())
    slot = f"experiment1.v1-run-{int(identity['formal_run_number']):02d}"
    result = {
        "schema_version": RUN_MANIFEST_SCHEMA,
        "run_id": identity["run_id"],
        "attempt_id": identity["attempt_id"],
        "attempt_key": identity["attempt_key"],
        "run_number": identity["formal_run_number"],
        "run_attempt_number": int(str(identity["attempt_id"]).rsplit("_", 1)[1]),
        "scientific_purpose": identity["purpose"],
        "allocation_slot_ref": slot,
        "allocation_slot_entry_digest": identity.get("allocation_slot_entry_digest"),
        "consumes_formal_slot": bool(identity["consumes_formal_slot"]),
        "formal_slot_effect": "accepted" if disposition == "accepted" else (
            "reserved" if identity["consumes_formal_slot"] else "none"
        ),
        "status": status,
        "created_at": metadata["started_at"],
        "updated_at": metadata["updated_at"],
        "run_dir": str(attempt_dir),
        "status_details": deepcopy(metadata.get("status_details") or {}),
        "allocation_snapshot": deepcopy(metadata.get("allocation_snapshot") or {}),
        "purpose_snapshot": deepcopy(metadata.get("purpose_snapshot") or {}),
        "reversal_pair_id": identity.get("reversal_pair_id"),
        "reversal_role": identity.get("reversal_role"),
        "pair_generation": identity.get("pair_generation"),
        # read-only surface of the write-once field
        # recorded by record_stream_loss_detected. Absent on manifests
        # written before this field existed --.get keeps that additive.
        "stream_loss_detected_at": metadata.get("stream_loss_detected_at"),
        # read-only surface of the write-once stamp set by
        # transition at the attempt's first RECORDING (None before / never).
        "recording_started_at": metadata.get("recording_started_at"),
        "campaign_id": metadata.get("semantic_campaign_id"),
    }
    return result


HEADSET_IDENTITY_FIELDS = ("quest_serial", "quest_build", "quest_browser_version", "source")
#: The block written before pm137 (A) added the browser version; still valid on file.
HEADSET_IDENTITY_FIELDS_V1 = ("quest_serial", "quest_build", "source")
HEADSET_IDENTITY_SOURCES = ("hardware", "emulator")


def _validate_headset_identity(value) -> None:
    if not isinstance(value, dict) or set(value) not in (set(HEADSET_IDENTITY_FIELDS), set(HEADSET_IDENTITY_FIELDS_V1)):
        raise ResearchProvenanceError("Headset identity block is malformed")
    for key in ("quest_serial", "quest_build", "quest_browser_version"):
        if key not in value:
            continue
        item = value[key]
        if item is not None and (not isinstance(item, str) or not item.strip()):
            raise ResearchProvenanceError(f"Headset identity {key} is invalid")
    if value["source"] is not None and value["source"] not in HEADSET_IDENTITY_SOURCES:
        raise ResearchProvenanceError("Headset identity source is invalid")


#: pm256 (F): the Run's measured display rates against the declared rates, written
#: once at Run stop (``vr.declared_rate_check.run_display_rates_block``).
DISPLAY_RATES_VERDICTS = ("pass", "fail", "incomplete")
DISPLAY_RATES_CONDITION_VERDICTS = ("pass", "fail", "not_measured")
DISPLAY_RATES_CONDITIONS = ("72", "80", "90", "120")


def _validate_display_rates(value) -> None:
    if not isinstance(value, dict) or value.get("verdict") not in DISPLAY_RATES_VERDICTS:
        raise ResearchProvenanceError("Run manifest display_rates block is malformed (verdict)")
    declared = value.get("declared")
    if declared is not None and not isinstance(declared, dict):
        raise ResearchProvenanceError("Run manifest display_rates block is malformed (declared)")
    measured = value.get("measured_by_condition")
    if not isinstance(measured, dict) or set(measured) != set(DISPLAY_RATES_CONDITIONS):
        raise ResearchProvenanceError("Run manifest display_rates block is malformed (conditions)")
    for item in measured.values():
        if not isinstance(item, dict) or item.get("verdict") not in DISPLAY_RATES_CONDITION_VERDICTS:
            raise ResearchProvenanceError("Run manifest display_rates block is malformed (condition verdict)")
    reasons = value.get("reasons")
    if not isinstance(reasons, list) or any(
        not isinstance(r, dict) or not isinstance(r.get("reason_code"), str) or not isinstance(r.get("text"), str)
        for r in reasons
    ):
        raise ResearchProvenanceError("Run manifest display_rates block is malformed (reasons)")
    if value["verdict"] == "fail" and not reasons:
        raise ResearchProvenanceError("Run manifest display_rates block fails without a reason")


def validate_run_manifest(value: dict, *, attempt_dir: str | Path | None = None) -> dict:
    try:
        if value["schema_version"] != RUN_MANIFEST_SCHEMA:
            raise ResearchProvenanceError("Unsupported Run manifest schema")
        identity = value["scientific_identity"]
        metadata = value["operational_metadata"]
        notes = value["human_notes"]
        purpose = AcquisitionPurpose(identity["purpose"])
        number = int(identity["formal_run_number"])
        run = human_run_id(number)
        attempt = str(identity["attempt_id"])
        attempt_number = parse_attempt_id(attempt)
        if identity["experiment_id"] != "experiment1":
            raise ResearchProvenanceError("Run manifest experiment identity mismatch")
        if identity["run_id"] != run or attempt != human_attempt_id(attempt_number):
            raise ResearchProvenanceError("Run/attempt ID is not canonical")
        if identity["attempt_key"] != attempt_key(number, attempt_number):
            raise ResearchProvenanceError("Attempt key mismatch")
        if identity["formal_slot"] != run:
            raise ResearchProvenanceError("Formal slot does not match Run ID")
        consumes = purpose is AcquisitionPurpose.MAIN_EXPERIMENT
        if identity["consumes_formal_slot"] is not consumes:
            raise ResearchProvenanceError("Purpose/formal-slot firewall mismatch")
        if identity["eligible_for_main_acceptance"] is not consumes:
            raise ResearchProvenanceError("Main-acceptance eligibility mismatch")
        if identity["run_plan_id"] != "experiment1.v1":
            raise ResearchProvenanceError("Frozen Run plan ID mismatch")
        if not str(identity["run_plan_sha256"]).startswith("sha256:"):
            raise ResearchProvenanceError("Frozen Run plan checksum is absent")
        sequence = list(identity["condition_sequence"])
        if len(sequence) != 96 or any(sequence.count(rate) != 24 for rate in (72, 80, 90, 120)):
            raise ResearchProvenanceError("Condition sequence is not the frozen 96-epoch design")
        if metadata["channels"] != EXPECTED_CHANNELS:
            raise ResearchProvenanceError("Run manifest must name CH1..CH16 exactly")
        if metadata["sample_rates_hz"] != EXPECTED_SAMPLE_RATES:
            raise ResearchProvenanceError("Run manifest sample rates must be Wireless 125 Hz and SD 250 Hz")
        if not isinstance(notes, dict):
            raise ResearchProvenanceError("Human notes must be an object")
        # Optional headset identity (M1 item 4): older manifests simply lack it.
        headset = (metadata.get("devices") or {}).get("headset")
        if headset is not None:
            _validate_headset_identity(headset)
        # Optional (pm256): manifests written before F simply lack it.
        if "display_rates" in value:
            _validate_display_rates(value["display_rates"])
        raw_paths: set[str] = set()
        for item in metadata["raw_files"]:
            relative = str(item["relative_path"])
            if not relative.startswith("raw/") or Path(relative).is_absolute() or ".." in Path(relative).parts:
                raise ResearchProvenanceError("Raw inventory paths must remain beneath raw/")
            if relative in raw_paths:
                raise ResearchProvenanceError("Raw inventory contains a duplicate path")
            raw_paths.add(relative)
            if int(item["byte_size"]) < 0 or not str(item["sha256"]).startswith("sha256:"):
                raise ResearchProvenanceError("Raw inventory size/checksum is invalid")
        if attempt_dir is not None:
            directory = Path(attempt_dir)
            if directory.name != attempt or directory.parent.name != run:
                raise ResearchProvenanceError("Run manifest IDs disagree with its directory")
            normalized = directory.as_posix().lower()
            expected_token = {
                AcquisitionPurpose.MAIN_EXPERIMENT: "/experiment1/main/",
                AcquisitionPurpose.TECHNICAL_VALIDATION: "/experiment1/technical_validation/",
                AcquisitionPurpose.PIPELINE_TEST: "/experiment1/pipeline_test/",
            }[purpose]
            if expected_token not in normalized:
                raise ResearchProvenanceError("Purpose root and Run manifest disagree")
        canonical_json_sha256(value)
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ResearchProvenanceError):
            raise
        raise ResearchProvenanceError("Malformed Experiment 1 Run manifest") from exc
    return value


def _effective_trust(trust_unchanged_files: bool | None) -> bool:
    """D-19: whether this read may trust an unchanged file. ``None`` follows the ambient read context
    (``trusting_unchanged_files``); outside it that is a full re-hash."""

    trust = reads_trust_unchanged() if trust_unchanged_files is None else bool(trust_unchanged_files)
    if full_rehash_forced():  # a decision point or a registry write lock beats even an explicit True
        trust = False
    return trust


def _file_digest(path: Path, trust_unchanged_files: bool | None, *, raw: bool = False) -> str:
    """D-19: a full re-hash (``file_sha256``) unless a display-only read asked to trust an unchanged file.
    A raw file's full re-hash is done at most once per computation (pm622, ``file_sha256_once``)."""

    if _effective_trust(trust_unchanged_files):
        return file_sha256_for_read(path)
    return file_sha256_once(path) if raw else file_sha256(path)


def verify_raw_inventory(
    attempt_dir: str | Path, manifest: dict | None = None, *, trust_unchanged_files: bool | None = None
) -> list[dict]:
    root = Path(attempt_dir)
    value = manifest or json.loads((root / "run_manifest.json").read_text(encoding="utf-8"))
    validate_run_manifest(value, attempt_dir=root)
    observed = []
    for item in value["operational_metadata"]["raw_files"]:
        path = root / item["relative_path"]
        if not path.is_file():
            raise ResearchProvenanceError(f"Raw input is missing: {item['relative_path']}")
        if path.stat().st_size != item["byte_size"] or _file_digest(path, trust_unchanged_files, raw=True) != item["sha256"]:
            raise ResearchProvenanceError(f"raw_integrity_failed: {item['relative_path']}")
        observed.append(deepcopy(item))
    return observed


def validate_qc_record(value: dict, *, manifest: dict | None = None) -> dict:
    required = {
        "schema_version", "run_id", "attempt_id", "purpose", "evaluated_at",
        "evaluator_version", "input_manifest", "raw_checksums", "hard_invariant_checks",
        "threshold_checks", "impedance", "warnings", "errors", "overall_status",
        "exclusion_reasons", "reviewer", "decision_at", "required_authorities",
    }
    missing = sorted(required - set(value))
    if missing or value.get("schema_version") != QC_SCHEMA:
        raise ResearchProvenanceError("Malformed Experiment 1 QC record")
    if value["overall_status"] not in {"passed", "failed", "blocked_pending_thresholds", "not_evaluable"}:
        raise ResearchProvenanceError("Unsupported QC overall status")
    if manifest is not None:
        identity = manifest["scientific_identity"]
        if any(value[key] != identity[key] for key in ("run_id", "attempt_id", "purpose")):
            raise ResearchProvenanceError("QC record does not bind the exact Run/attempt/purpose")
        expected = [
            {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
            for item in manifest["operational_metadata"]["raw_files"]
        ]
        if value["raw_checksums"] != expected:
            raise ResearchProvenanceError("QC raw inventory does not match the Run manifest")
    canonical_json_sha256(value)
    return value


def acquire_backend_instance_lock(data_root: str | Path):
    """Non-blocking exclusive flock on ``<data_root>/.backend_instance.lock`` (PR E2).

    Returns the open file (the caller keeps it referenced for the process lifetime) or
    None if another process holds it or on any error. The kernel frees it on SIGKILL.
    """

    handle = None
    try:
        root = Path(data_root)
        root.mkdir(parents=True, exist_ok=True)
        handle = open(root / ".backend_instance.lock", "a+")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except Exception:  # noqa: BLE001 -- fail safe: no lock, no abort
        if handle is not None:
            handle.close()
        return None


class ResearchProvenanceStore:
    """Atomic new-format allocation, mutation, import, QC, and acceptance."""

    def __init__(self, data_root: str | Path = "data") -> None:
        self.data_root = Path(data_root)
        self.root = self.data_root / "experiment1"
        self.accepted_path = self.root / "main" / "accepted_attempts.json"
        self._lock = threading.RLock()

    def _new_accepted_index(self) -> dict:
        return {
            "schema_version": ACCEPTED_ATTEMPTS_SCHEMA,
            "experiment_id": "experiment1",
            "updated_at": _now(),
            "accepted": {},
            "pair_state_schema_version": PAIR_STATE_SCHEMA,
            "pair_states": {},
            "pending_pair_acceptance": {},
            "accepted_pairs": {},
        }

    @staticmethod
    def _active_pair_generation(index: dict, pair_id: str) -> int:
        state = index["pair_states"].get(pair_id)
        if state is None:
            return 1
        return int(state["active_generation"])

    @always_full_rehash
    def allocate(
        self,
        allocation_snapshot: dict,
        purpose_snapshot: dict,
        *,
        operator_id: str | None = None,
        context_id: str | None = None,
        semantic_campaign_id: str | None = None,
    ) -> dict:
        purpose = AcquisitionPurpose(purpose_snapshot["purpose"])
        run_number = int(allocation_snapshot["run_number"])
        run = human_run_id(run_number)
        semantic_campaign_id = _checked_semantic_campaign_id(semantic_campaign_id)
        purpose_base = _purpose_root(self.root, purpose, context_id=context_id or purpose_snapshot.get("context_id"))
        run_root = purpose_base / run
        allocation_lock = purpose_base / ".attempt_allocation.json"
        if purpose is AcquisitionPurpose.MAIN_EXPERIMENT:
            pair_id = str(allocation_snapshot["reversal_pair_id"])
            with (
                self._lock,
                registry_write_lock(self.accepted_path),
                registry_write_lock(allocation_lock),
            ):
                index = self.accepted_index()
                index = self._reconcile_committed_qc_failures_locked(index, pair_id)
                generation = self._active_pair_generation(index, pair_id)
                pair_state = index["pair_states"].get(pair_id)
                if (
                    pair_state is not None
                    and pair_state["generations"][str(generation)]["state"]
                    == "accepted"
                ):
                    raise ResearchProvenanceError(
                        "An accepted pair generation cannot allocate replacement attempts"
                    )
                return self._allocate_locked(
                    allocation_snapshot,
                    purpose_snapshot,
                    purpose=purpose,
                    run_root=run_root,
                    run_number=run_number,
                    run=run,
                    operator_id=operator_id,
                    pair_generation=generation,
                    semantic_campaign_id=semantic_campaign_id,
                )
        with self._lock, registry_write_lock(allocation_lock):
            return self._allocate_locked(
                allocation_snapshot,
                purpose_snapshot,
                purpose=purpose,
                run_root=run_root,
                run_number=run_number,
                run=run,
                operator_id=operator_id,
                pair_generation=None,
                semantic_campaign_id=semantic_campaign_id,
            )

    def _allocate_locked(
        self,
        allocation_snapshot: dict,
        purpose_snapshot: dict,
        *,
        purpose: AcquisitionPurpose,
        run_root: Path,
        run_number: int,
        run: str,
        operator_id: str | None,
        pair_generation: int | None,
        semantic_campaign_id: str | None = None,
    ) -> dict:
        run_root.mkdir(parents=True, exist_ok=True)
        existing = []
        for path in run_root.glob("attempt_*"):
            if not path.is_dir():
                continue
            try:
                existing.append(parse_attempt_id(path.name))
            except ResearchProvenanceError:
                continue
        number = max(existing, default=0) + 1
        while True:
            attempt = human_attempt_id(number)
            directory = run_root / attempt
            try:
                directory.mkdir(parents=False, exist_ok=False)
                break
            except FileExistsError:
                number += 1
        for subdir in ("raw/wireless", "raw/host_events", "raw/impedance", "raw/sd", "derived"):
            (directory / subdir).mkdir(parents=True, exist_ok=False)
        commit, clean = _git_state()
        now = _now()
        identity = {
            "experiment_id": "experiment1",
            "formal_run_number": run_number,
            "run_id": run,
            "attempt_id": attempt,
            "attempt_key": attempt_key(run_number, number),
            "purpose": purpose.value,
            "formal_slot": run,
            "consumes_formal_slot": purpose is AcquisitionPurpose.MAIN_EXPERIMENT,
            "eligible_for_main_acceptance": purpose is AcquisitionPurpose.MAIN_EXPERIMENT,
            "run_plan_id": "experiment1.v1",
            "run_plan_sha256": allocation_snapshot["allocation_byte_digest"],
            "allocation_slot_entry_digest": allocation_snapshot.get("allocation_slot_entry_digest"),
            "sequence_digest": allocation_snapshot.get("sequence_digest"),
            "condition_sequence": list(allocation_snapshot["flat_sequence"]),
            "reversal_pair_id": allocation_snapshot["reversal_pair_id"],
            "reversal_role": allocation_snapshot["reversal_role"],
        }
        if pair_generation is not None:
            identity["pair_generation"] = int(pair_generation)
        manifest = {
            "schema_version": RUN_MANIFEST_SCHEMA,
            "scientific_identity": identity,
            "operational_metadata": {
                "started_at": now,
                "completed_at": None,
                "updated_at": now,
                "operator_id": str(operator_id or purpose_snapshot.get("operator_id") or "not_recorded"),
                "git_commit": commit,
                "tracked_tree_clean": clean,
                "software_version": _software_version(),
                "host": {
                    "os": platform.system(),
                    "architecture": platform.machine(),
                    "hostname_or_code": socket.gethostname(),
                },
                "devices": {},
                "brainflow_version": None,
                "sample_rates_hz": deepcopy(EXPECTED_SAMPLE_RATES),
                "channels": list(EXPECTED_CHANNELS),
                "raw_files": [],
                "impedance": {"preflight_ref": None, "postflight_ref": None},
                # Audit B row m1: only Main writes qc.json (``finalize_main_operational_qc``);
                # no other purpose points at a file that is never written.
                "qc_ref": "qc.json" if purpose is AcquisitionPurpose.MAIN_EXPERIMENT else None,
                "disposition": "reserved",
                # the campaign id this attempt's marker identity is made
                # from, written HERE, at allocation, before any card file opens.
                # The Run's markers and every later match read it from this
                # record, never from "the current campaign".
                "semantic_campaign_id": semantic_campaign_id,
                "retry_of_attempt_id": human_attempt_id(number - 1) if number > 1 else None,
                "status_details": {},
                # (D16_DESIGN_TO_CODE_PLAN_2026-09-08.md §4)
                # written once, at the moment stream loss is detected, by
                # record_stream_loss_detected. Never rewritten afterward.
                "stream_loss_detected_at": None,
                "allocation_snapshot": deepcopy(allocation_snapshot),
                "purpose_snapshot": deepcopy(purpose_snapshot),
            },
            "human_notes": {
                "operator_notes": "",
                "exceptional_events": [],
                "reviewed_by": None,
                "reviewed_at": None,
            },
        }
        # Main test mode (pm160): the label is written INTO the record, before it is
        # validated and digested; a no-op for real data in real mode.
        main_test_mode.stamp(manifest, data_root=self.data_root)
        validate_run_manifest(manifest, attempt_dir=directory)
        atomic_write_json(directory / "run_manifest.json", manifest)
        return _manifest_state(manifest, directory)

    def load(self, attempt_dir: str | Path) -> dict:
        root = Path(attempt_dir)
        try:
            value = json.loads((root / "run_manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResearchProvenanceError("Run manifest is missing or unreadable") from exc
        return validate_run_manifest(value, attempt_dir=root)

    def state(self, attempt_dir: str | Path) -> dict:
        root = Path(attempt_dir)
        manifest = self.load(root)
        state = _manifest_state(manifest, root)
        identity = manifest["scientific_identity"]
        if identity["purpose"] == "MAIN_EXPERIMENT":
            entry = self.accepted_index()["accepted"].get(identity["run_id"])
            if entry is not None and entry["attempt_id"] == identity["attempt_id"]:
                state["status"] = "ACCEPTED"
                state["formal_slot_effect"] = "accepted"
                state["status_details"].update({
                    "operator_identity": entry["operator_identity"],
                    "reason": entry["reason"],
                    "qc_publication_ref": str(root / "qc.json"),
                    "acceptance_evidence_digest": entry["acceptance_evidence_digest"],
                })
        return state

    def _is_accepted_attempt(self, identity: dict) -> bool:
        """A write's immutability guard (pm622): whether this attempt is the accepted one of its Run. It reads the
        validated ledger trusting unchanged files (``trusting_unchanged_files_for_write_guard``): this is not a
        D-19 point, so a Run-end write on the event loop does not re-hash every accepted Run's raw data. A changed
        file is re-hashed and a mismatch still raises (the write fails closed)."""

        with trusting_unchanged_files_for_write_guard():
            entry = self.accepted_index()["accepted"].get(identity["run_id"])
        return entry is not None and entry["attempt_id"] == identity["attempt_id"]

    def _refuse_if_final(self, manifest: dict, target: str) -> None:
        """The one rule both ``transition`` and ``import_sd`` apply.

        Caller holds the manifest lock. Raises before anything is written.
        """
        identity = manifest["scientific_identity"]
        if self._is_accepted_attempt(identity):
            raise ResearchProvenanceError("Accepted attempts are immutable")
        current = manifest["operational_metadata"]["disposition"]
        if current in FINAL_DISPOSITIONS and current != target:
            raise ResearchProvenanceError("A final attempt disposition cannot be replaced")

    @always_full_rehash
    def transition(self, attempt_dir: str | Path, disposition: str, **details) -> dict:
        root = Path(attempt_dir)
        normalized = str(disposition).strip().lower()
        aliases = {
            "reserved": "reserved", "recording": "recording", "acquisition_complete": "acquisition_complete",
            "awaiting_sd": "awaiting_sd", "core_sealed": "awaiting_sd", "sd_attached": "sd_attached",
            "qc_running": "qc_running", "qc_passed": "qc_passed", "qc_failed": "qc_failed",
            "qc_blocked_pending_thresholds": "not_evaluable", "qc_not_evaluable": "not_evaluable",
            "accepted": "accepted", "rejected": "excluded", "aborted": "aborted",
        }
        normalized = aliases.get(normalized, normalized)
        allowed = set(aliases.values())
        if normalized not in allowed:
            raise ResearchProvenanceError(f"Unsupported attempt disposition: {disposition}")
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            self._refuse_if_final(manifest, normalized)
            if normalized == "accepted":
                raise ResearchProvenanceError("Acceptance must use the atomic accepted-attempt transaction")
            metadata = manifest["operational_metadata"]
            metadata["disposition"] = normalized
            metadata["updated_at"] = _now()
            if normalized in {"acquisition_complete", "awaiting_sd", "sd_attached", "aborted"}:
                metadata["completed_at"] = metadata["completed_at"] or _now()
            if normalized == "recording" and not metadata.get("recording_started_at"):
                # written once, the first time the attempt enters
                # RECORDING (``ProtocolRunManager.start`` transitions only after the
                # board start returned), never rewritten. An attempt refused before
                # the board (ABORTED with ``physical_acquisition_start_failed``) never
                # has it. Absent on manifests written before it existed.
                #  It means the board start RETURNED, not that the
                # board was touched: a start that sent commands and then raised (a
                # refused readback, a missing SD acknowledgement) never has it either.
                metadata["recording_started_at"] = _now()
            if details:
                metadata.setdefault("status_details", {}).update(deepcopy(details))
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return _manifest_state(manifest, root)

    def abort_stale_recording_attempts(self, reason: str) -> list[str]:
        """PR E2: end non-Main attempts a killed backend left RECORDING, as ABORTED (kept on disk).

        Call only at process start, when no conductor can hold a Run. Main is excluded
        (it has its own reconcile path). Idempotent; one INFO line per attempt.
        """

        aborted: list[str] = []
        for purpose_dir in ("technical_validation", "pipeline_test"):
            for manifest_path in sorted((self.root / purpose_dir).glob("*/run_*/attempt_*/run_manifest.json")):
                attempt_dir = manifest_path.parent
                try:
                    if self.load(attempt_dir)["operational_metadata"]["disposition"] != "recording":
                        continue
                    self.transition(attempt_dir, "aborted", abort_reason=reason)
                except (ResearchProvenanceError, OSError, ValueError, KeyError):
                    logger.warning("Could not end stale attempt %s", attempt_dir, exc_info=True)
                    continue
                logger.info("Attempt %s/%s was RECORDING when the backend stopped; ended ABORTED (%s)",
                            attempt_dir.parent.name, attempt_dir.name, reason)
                aborted.append(attempt_dir.name)
        return aborted

    @always_full_rehash
    def record_raw_files(self, attempt_dir: str | Path, files: Iterable[tuple[str, str | Path]]) -> list[dict]:
        root = Path(attempt_dir)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            metadata = manifest["operational_metadata"]
            indexed = {item["relative_path"]: item for item in metadata["raw_files"]}
            for role, source in files:
                path = Path(source)
                try:
                    relative = path.relative_to(root).as_posix()
                except ValueError as exc:
                    raise ResearchProvenanceError("Raw file is outside its attempt directory") from exc
                if not relative.startswith("raw/") or not path.is_file():
                    raise ResearchProvenanceError("Only existing files beneath raw/ may be inventoried")
                item = {
                    "role": str(role),
                    "relative_path": relative,
                    "original_name": path.name,
                    "byte_size": path.stat().st_size,
                    "sha256": file_sha256_once(path),
                    "created_or_imported_at": _now(),
                }
                previous = indexed.get(relative)
                if previous is not None and any(previous[key] != item[key] for key in ("byte_size", "sha256")):
                    raise ResearchProvenanceError(f"Write-once raw file changed: {relative}")
                if previous is None:
                    metadata["raw_files"].append(item)
                    indexed[relative] = item
            metadata["raw_files"].sort(key=lambda item: item["relative_path"])
            metadata["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return verify_raw_inventory(root, manifest)

    @always_full_rehash
    def record_hardware_identity(self, attempt_dir: str | Path, identity: dict) -> dict:
        """Persist the application-reported EEG identity in ordinary Run provenance."""

        root = Path(attempt_dir)
        snapshot = deepcopy(identity)
        required = {
            "brainflow_board_id",
            "board_family",
            "hardware_description",
            "serial_port",
            "configured_channel_count",
            "firmware_version",
            "firmware_query_status",
            "brainflow_version",
        }
        if not isinstance(snapshot, dict) or not required.issubset(snapshot):
            raise ResearchProvenanceError("Hardware identity snapshot is incomplete")
        # pm137 (A), review F4: the dongle firmware is not readable; recorded
        # honestly as not available with the reason (never compared).
        from eeg.contracts.report_authority import DONGLE_FIRMWARE_NOT_AVAILABLE_REASON, NOT_AVAILABLE

        snapshot.setdefault("dongle_firmware", NOT_AVAILABLE)
        snapshot.setdefault("dongle_firmware_reason", DONGLE_FIRMWARE_NOT_AVAILABLE_REASON)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            scientific_identity = manifest["scientific_identity"]
            if self._is_accepted_attempt(scientific_identity):
                raise ResearchProvenanceError("Accepted attempts are immutable")
            metadata = manifest["operational_metadata"]
            metadata.setdefault("devices", {})["eeg"] = snapshot
            metadata["brainflow_version"] = snapshot.get("brainflow_version")
            metadata["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return deepcopy(snapshot)

    @always_full_rehash
    def record_headset_identity(self, attempt_dir: str | Path, identity: dict) -> dict:
        """Persist the headset identity (Quest serial and build fingerprint) in
        ordinary Run provenance, at ``operational_metadata.devices.headset``.

        Written once per attempt: the same identity again is a no-op, a
        different one is refused, and an accepted attempt is immutable (the
        same rule as :meth:`record_hardware_identity`). A value the live setup
        could not read is recorded as ``None``, never guessed."""

        root = Path(attempt_dir)
        if not isinstance(identity, dict):
            raise ResearchProvenanceError("Headset identity snapshot is incomplete")
        snapshot = {key: identity.get(key) for key in HEADSET_IDENTITY_FIELDS}
        _validate_headset_identity(snapshot)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            scientific_identity = manifest["scientific_identity"]
            if self._is_accepted_attempt(scientific_identity):
                raise ResearchProvenanceError("Accepted attempts are immutable")
            metadata = manifest["operational_metadata"]
            devices = metadata.setdefault("devices", {})
            previous = devices.get("headset")
            if previous is not None:
                # Written once: a later start of the same attempt never rewrites
                # it. A known value that disagrees is refused (a different
                # headset); an unreadable (None) value on either side is not a
                # disagreement and keeps the first record unchanged.
                conflicts = [
                    key for key in HEADSET_IDENTITY_FIELDS
                    if previous.get(key) is not None and snapshot[key] is not None
                    and previous.get(key) != snapshot[key]
                ]
                if conflicts:
                    raise ResearchProvenanceError(
                        "Headset identity is written once per attempt: "
                        + ", ".join(conflicts) + " differ"
                    )
                return deepcopy(previous)
            devices["headset"] = snapshot
            metadata["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return deepcopy(snapshot)

    @always_full_rehash
    def record_display_rates(self, attempt_dir: str | Path, block: dict) -> dict:
        """Persist the Run's ``display_rates`` block (pm256, F): the declared record
        it was judged against, the measured Run mean per condition and the verdict.

        Written once at Run stop, like ``operator_mode``: the same block again is a
        no-op, a different one is refused, and an accepted attempt is immutable. The
        board-clock verdict (the Run's board rate against the host, pm258) is written by QC into the Run's
        derived QC record, never here."""

        root = Path(attempt_dir)
        snapshot = json.loads(json.dumps(block))
        _validate_display_rates(snapshot)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            scientific_identity = manifest["scientific_identity"]
            if self._is_accepted_attempt(scientific_identity):
                raise ResearchProvenanceError("Accepted attempts are immutable")
            existing = manifest.get("display_rates")
            if existing is not None:
                if existing != snapshot:
                    raise ResearchProvenanceError(
                        "display_rates is written once per attempt and cannot be changed once recorded"
                    )
                return deepcopy(existing)
            manifest["display_rates"] = snapshot
            manifest["operational_metadata"]["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return deepcopy(snapshot)

    def record_operator_mode(self, attempt_dir: str | Path, operator_mode: dict) -> dict:
        """Persist the exact ``operator_mode`` record into the canonical Run manifest.

``ProtocolRunManager.start`` already
        stamps ``operator_mode`` (``eeg.contracts.operator_mode``) onto its own
        in-memory manifest, but for a "simple" (ordinary/pipeline_test) Run
        that in-memory manifest is written to ``run_parameters.json`` -- a
        different, non-canonical file -- never to this store's
        ``run_manifest.json``, which is the file the ordinary-pipeline stages
        (SD attach, extraction, QC) and a operator actually read. This
        is the one place that writes it into the file that matters. Write-once,
        like a raw file: ``operator_mode`` is a fact about how the Run was
        acquired, and a caller attempting to record a different value after
        the fact is refused rather than silently overwriting the original.
        """

        root = Path(attempt_dir)
        snapshot = deepcopy(operator_mode)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            existing = manifest.get("operator_mode")
            if existing is not None:
                if existing != snapshot:
                    raise ResearchProvenanceError(
                        "operator_mode is write-once and cannot be changed once recorded"
                    )
                return deepcopy(existing)
            manifest["operator_mode"] = snapshot
            manifest["operational_metadata"]["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return deepcopy(snapshot)

    def record_virtual_clock(self, attempt_dir: str | Path, virtual_clock: dict) -> dict:
        """Persist the resolved "both" virtual clock into the canonical Run manifest.

         fix round: the same gap ``record_operator_mode``
 was written to close -- ``clock_scale``/
        ``virtual_clock`` (``eeg.contracts.virtual_clock``) reached only
        ``ProtocolRunManager``'s own in-memory manifest
        (``run_parameters.json``/``raw/host_events/protocol_runtime.json``),
        never this store's ``run_manifest.json``, the file a operator
        or analysis stage actually reads. This is the one place that writes
        it into the file that matters. Write-once, like ``operator_mode``:
        the resolved clock is a fact about how the Run was acquired, and a
        caller attempting to record a different value after the fact is
        refused rather than silently overwriting the original.
        """

        root = Path(attempt_dir)
        snapshot = deepcopy(virtual_clock)
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            existing = manifest.get("virtual_clock")
            if existing is not None:
                if existing != snapshot:
                    raise ResearchProvenanceError(
                        "virtual_clock is write-once and cannot be changed once recorded"
                    )
                return deepcopy(existing)
            manifest["virtual_clock"] = snapshot
            manifest["operational_metadata"]["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return deepcopy(snapshot)

    def record_config_fingerprint(self, attempt_dir: str | Path, config_fingerprint: str) -> str:
        """Persist the Arm-time ``config_fingerprint`` into the canonical Run manifest.

        (Dry Run 3 gap) Arm already
        freezes ``eeg.study_config.fingerprint`` into ``SessionManifest.
        config_fingerprint`` (``eeg/arm_sequence.py``), but that session-level
        value never reached the per-Run ``run_manifest.json`` a "simple"
        (ordinary/pipeline_test) Run's own canonical manifest is -- the exact
        same class of gap ``record_operator_mode``/``record_virtual_clock``
 already closed
        for ``operator_mode`` and the resolved virtual clock. This is the one
        place that writes it into the file the extraction/dataset/report
        stages and a operator actually read. Write-once, like those
        two: the Arm-bound config fingerprint is a fact about how the Run was
        acquired, and a caller attempting to record a different value after
        the fact is refused rather than silently overwriting the original.
        """

        root = Path(attempt_dir)
        value = str(config_fingerprint)
        if not value:
            # an empty value is
            # never a real fingerprint (eeg.study_config.fingerprint always
            # returns a non-empty "sha256:..." string; "" is only
            # SessionManifest's own pre-freeze default, eeg/arm_sequence.py).
            # Refusing it here, like operator_mode/virtual_clock refuse a
            # malformed record, keeps a caller from permanently write-once
            # locking a Run out with a value that was never meant to be
            # recorded at all.
            raise ResearchProvenanceError(
                "config_fingerprint must be a non-empty value"
            )
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            existing = manifest.get("config_fingerprint")
            if existing is not None:
                if existing != value:
                    raise ResearchProvenanceError(
                        "config_fingerprint is write-once and cannot be changed once recorded"
                    )
                return existing
            manifest["config_fingerprint"] = value
            manifest["operational_metadata"]["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return value

    FROZEN_IDENTITY_KEYS = ("runtime_fingerprint", "methodology_digest", "signature_id")

    def record_frozen_software_and_protocol_identity(
        self, attempt_dir: str | Path, identity: Mapping[str, str]
    ) -> dict[str, str]:
        """persist the Arm-frozen ``runtime_fingerprint``, signed
        ``methodology_digest`` and ``signature_id`` into the canonical Run
        manifest, beside ``config_fingerprint``. Write-once per key, like
        ``record_config_fingerprint``; a different later value is refused. Only
        known, non-empty values are written; new Runs only -- an existing
        manifest is never rewritten to add them."""

        root = Path(attempt_dir)
        wanted = {
            key: str(identity[key])
            for key in self.FROZEN_IDENTITY_KEYS
            if identity.get(key)
        }
        if not wanted:
            return {}
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            for key, value in wanted.items():
                existing = manifest.get(key)
                if existing is not None and existing != value:
                    raise ResearchProvenanceError(
                        f"{key} is write-once and cannot be changed once recorded"
                    )
            if all(manifest.get(key) == value for key, value in wanted.items()):
                return wanted
            manifest.update(wanted)
            manifest["operational_metadata"]["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return wanted

    @always_full_rehash
    def record_stream_loss_detected(
        self, attempt_dir: str | Path, *, detected_at: str | None = None
    ) -> str:
        """Write once, at the moment of detection, and never rewrite.

        (`D16_DESIGN_TO_CODE_PLAN_2026-09-08.md` §4)
        one of the additive manifest fields recorded once, at the moment the
        event happens. This is pure ledger bookkeeping -- it does not detect
        stream loss itself (that is the acquisition-layer detector's job,
        the slice) and it is not a Main-acceptance transaction.
        """

        root = Path(attempt_dir)
        timestamp = str(detected_at) if detected_at is not None else _now()
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            scientific_identity = manifest["scientific_identity"]
            if self._is_accepted_attempt(scientific_identity):
                raise ResearchProvenanceError("Accepted attempts are immutable")
            metadata = manifest["operational_metadata"]
            existing = metadata.get("stream_loss_detected_at")
            if existing is not None and existing != timestamp:
                raise ResearchProvenanceError(
                    "stream_loss_detected_at is write-once and cannot be rewritten"
                )
            metadata["stream_loss_detected_at"] = timestamp
            metadata["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return timestamp

    @always_full_rehash
    def import_sd(self, attempt_dir: str | Path, source_file: str | Path, *, provenance: str) -> dict:
        root = Path(attempt_dir)
        source = Path(source_file)
        if not source.is_file():
            raise FileNotFoundError(source)
        safe_name = source.name
        destination = root / "raw" / "sd" / safe_name
        source_resolved = source.resolve(strict=True)
        destination_resolved = destination.resolve(strict=False)
        if source_resolved == destination_resolved or root.resolve(strict=False) in source_resolved.parents:
            raise ResearchProvenanceError("SD source/destination identity is ambiguous")
        # refuse an attempt with a final disposition BEFORE any copy, with the rule
        # ``transition`` applies for ``sd_attached``; nothing is written for a refused attempt.
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            self._refuse_if_final(self.load(root), "sd_attached")
        with self._lock, registry_write_lock(root / "sd_import.json"):
            manifest = self.load(root)
            self._refuse_if_final(manifest, "sd_attached")
            raw_files = manifest["operational_metadata"]["raw_files"]
            existing_sd = [item for item in raw_files if item["role"] == "sd"]
            destination_relative = destination.relative_to(root).as_posix()
            destination_claim = next(
                (item for item in raw_files if item["relative_path"] == destination_relative),
                None,
            )
            if existing_sd:
                raise FileExistsError("This attempt already has an imported original SD file")
            if destination_claim is not None:
                raise ResearchProvenanceError(
                    "Run manifest already claims the intended SD destination without an original-SD role"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            unexplained = [path for path in destination.parent.iterdir() if path.is_file()]
            if destination.exists():
                if len(unexplained) != 1 or unexplained[0] != destination:
                    raise ResearchProvenanceError("Multiple unexplained SD files prevent import recovery")
                source_size = source.stat().st_size
                source_digest = file_sha256(source)
                if source.stat().st_size != source_size:
                    raise ResearchProvenanceError("SD source changed while its identity was verified")
                if destination.stat().st_size != source_size or file_sha256(destination) != source_digest:
                    raise ResearchProvenanceError(
                        "Existing uninventoried SD destination differs from the supplied source"
                    )
            else:
                if unexplained:
                    raise ResearchProvenanceError("Unexplained SD files prevent a new import")
                temporary = destination.with_name(f".import-{os.getpid()}-{threading.get_ident()}.tmp")
                try:
                    with source.open("rb") as reader, temporary.open("xb") as writer:
                        shutil.copyfileobj(reader, writer, length=1024 * 1024)
                        writer.flush()
                        os.fsync(writer.fileno())
                    source_size = source.stat().st_size
                    source_digest = file_sha256(source)
                    if temporary.stat().st_size != source_size or file_sha256(temporary) != source_digest:
                        raise ResearchProvenanceError("SD import copy verification failed")
                    os.replace(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
            inventory = self.record_raw_files(root, [("sd", destination)])
            self.transition(root, "sd_attached", sd_import_provenance=str(provenance))
        # T-432, record only: count wireless packet skips against the card into
        # derived/ (never raw/), off this path; it never raises and changes nothing here.
        from eeg.acquisition.wireless_skip_counter import schedule_wireless_discontinuities

        schedule_wireless_discontinuities(root)
        item = next(entry for entry in inventory if entry["relative_path"] == destination.relative_to(root).as_posix())
        identity = manifest["scientific_identity"]
        return {
            "schema_version": "experiment1_sd_import.v1",
            "status": "complete",
            "format": "simple_manifest",
            "run_id": identity["run_id"],
            "attempt_id": identity["attempt_id"],
            "scientific_purpose": identity["purpose"],
            "raw_file": item["relative_path"],
            "size_bytes": item["byte_size"],
            "sha256": item["sha256"],
            "provenance": str(provenance),
            "run_manifest": str(root / "run_manifest.json"),
        }

    def record_impedance_evidence(
        self, attempt_dir: str | Path, phase: str, evidence: dict
    ) -> dict:
        root = Path(attempt_dir)
        normalized = str(phase).strip().lower()
        if normalized not in {"pre", "post"}:
            raise ResearchProvenanceError("Impedance phase must be pre or post")
        with self._lock, registry_write_lock(root / "run_manifest.json"):
            manifest = self.load(root)
            directory = root / "raw" / "impedance"
            directory.mkdir(parents=True, exist_ok=True)
            number = 1
            while (directory / f"{normalized}_{number:02d}.json").exists():
                number += 1
            path = directory / f"{normalized}_{number:02d}.json"
            atomic_write_json(path, deepcopy(evidence))
            relative = path.relative_to(root).as_posix()
            item = {
                "role": "impedance",
                "relative_path": relative,
                "original_name": path.name,
                "byte_size": path.stat().st_size,
                "sha256": file_sha256(path),
                "created_or_imported_at": _now(),
            }
            metadata = manifest["operational_metadata"]
            metadata["raw_files"].append(item)
            metadata["raw_files"].sort(key=lambda value: value["relative_path"])
            metadata["impedance"][f"{normalized}flight_ref"] = relative
            metadata["updated_at"] = _now()
            validate_run_manifest(manifest, attempt_dir=root)
            atomic_write_json(root / "run_manifest.json", manifest)
            return item

    @always_full_rehash
    def write_qc(self, attempt_dir: str | Path, record: dict) -> dict:
        root = Path(attempt_dir)
        with self._lock, registry_write_lock(root / "qc.json"):
            manifest = self.load(root)
            verify_raw_inventory(root, manifest)
            value = validate_qc_record(deepcopy(record), manifest=manifest)
            qc_path = root / "qc.json"
            if qc_path.exists():
                try:
                    existing = json.loads(qc_path.read_text(encoding="utf-8"))
                    validate_qc_record(existing, manifest=manifest)
                except (OSError, json.JSONDecodeError, ResearchProvenanceError) as exc:
                    raise ResearchProvenanceError(
                        "Existing operational QC record is unreadable or invalid"
                    ) from exc
                existing_semantic = {
                    key: item for key, item in existing.items() if key != "evaluated_at"
                }
                value_semantic = {
                    key: item for key, item in value.items() if key != "evaluated_at"
                }
                if canonical_json_sha256(existing_semantic) != canonical_json_sha256(value_semantic):
                    raise ResearchProvenanceError(
                        "An exact attempt may not replace its existing operational QC record"
                    )
                if existing["overall_status"] == "failed":
                    self._reconcile_qc_failed_attempt(root, existing)
                return existing
            atomic_write_json(qc_path, value)
            mapped = {
                "passed": "qc_passed", "failed": "qc_failed",
                "blocked_pending_thresholds": "not_evaluable", "not_evaluable": "not_evaluable",
            }[value["overall_status"]]
            self.transition(root, mapped, qc_publication_ref=str(root / "qc.json"), qc_overall_status=value["overall_status"])
            if value["overall_status"] == "failed":
                self._reconcile_qc_failed_attempt(root, value)
            return value

    def _materialize_pair_state(self, index: dict, pair_id: str) -> dict:
        state = index["pair_states"].get(pair_id)
        if state is None:
            state = {
                "reversal_pair_id": pair_id,
                "active_generation": 1,
                "generations": {
                    "1": {"state": "active", "final_technical_invalidity": None}
                },
            }
            index["pair_states"][pair_id] = state
        return state

    def _current_candidate(
        self, pair_id: str, generation: int, run_number: int
    ) -> tuple[Path, dict] | None:
        run_root = self.root / "main" / human_run_id(run_number)
        candidates: list[tuple[int, Path, dict]] = []
        for path in run_root.glob("attempt_*"):
            if not path.is_dir():
                continue
            try:
                ordinal = parse_attempt_id(path.name)
                manifest = self.load(path)
                identity = manifest["scientific_identity"]
                if identity.get("purpose") != "MAIN_EXPERIMENT":
                    continue
                candidate_generation = identity.get("pair_generation")
                if candidate_generation is None:
                    continue
                pair = _pair_identity(manifest)
            except ResearchProvenanceError:
                raise
            if pair["pair_generation"] != int(generation):
                continue
            if pair["reversal_pair_id"] != pair_id:
                raise ResearchProvenanceError(
                    "A formal slot contains contradictory pair identity in one generation"
                )
            candidates.append((ordinal, path, manifest))
        if not candidates:
            return None
        _ordinal, path, manifest = max(candidates, key=lambda item: item[0])
        return path, manifest

    @staticmethod
    def _formal_runs_for_pair(reversal_pair_id: str) -> tuple[int, int]:
        pair_id = str(reversal_pair_id).strip()
        if not pair_id:
            raise ResearchProvenanceError("Reversal-pair identity is required")
        try:
            matching_slots = [
                slot
                for slot in FrozenAllocationRuntime().list_slots()
                if slot.get("reversal_pair_id") == pair_id
            ]
            runs = tuple(sorted(int(slot["run_number"]) for slot in matching_slots))
        except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
            raise ResearchProvenanceError(
                "Frozen allocation pair-slot mapping is unreadable or malformed"
            ) from exc
        if len(matching_slots) != 2 or len(set(runs)) != 2:
            raise ResearchProvenanceError(
                "Frozen allocation must map each reversal pair to exactly two formal runs"
            )
        odd_run, even_run = runs
        if odd_run % 2 != 1 or even_run != odd_run + 1:
            raise ResearchProvenanceError(
                "Frozen allocation reversal-pair runs must be odd/even consecutive slots"
            )
        if any(slot.get("reversal_pair_id") != pair_id for slot in matching_slots):
            raise ResearchProvenanceError(
                "Frozen allocation pair-slot identity is contradictory"
            )
        return odd_run, even_run

    @staticmethod
    def _require_scientific_firewall(qc: dict) -> None:
        if qc.get("scientific_analysis_generated") is not False:
            raise ResearchProvenanceError(
                "Technical finality/acceptance requires a clean scientific-output firewall"
            )

    @staticmethod
    def _partner_qc_failure_in_superseded_generation(existing: dict, expected: dict) -> bool:
        """eeg-review F2 (4-5 Dec sitting): the OTHER member of a pair generation that is already set
        aside fails its own operational QC too. Its qc.json and QC_FAILED disposition are already
        written; the generation stays superseded by the first member's record, which is returned
        unchanged (nothing is rewritten, dropped or added). Only this exact shape is tolerated: same
        pair and generation, the partner's formal Run (a different slot), reason ``qc_failed`` from the
        immutable operational QC. Any other difference (another record for the SAME attempt or slot,
        another reason class or source) is still a conflict and raises."""

        return (
            expected.get("reason_class") == "qc_failed"
            and expected.get("provenance_source") == "immutable_operational_qc"
            and existing.get("schema_version") == expected.get("schema_version")
            and existing.get("reversal_pair_id") == expected.get("reversal_pair_id")
            and existing.get("pair_generation") == expected.get("pair_generation")
            and existing.get("formal_run_number") != expected.get("formal_run_number")
            and existing.get("affected_attempt_key") != expected.get("affected_attempt_key")
        )

    def _apply_finality_locked(
        self,
        index: dict,
        attempt_dir: Path,
        *,
        reason_class: str,
        technical_evidence_ref: str,
        technical_evidence_digest: str,
        provenance_source: str,
    ) -> dict:
        manifest = self.load(attempt_dir)
        pair = _pair_identity(manifest)
        pair_id = pair["reversal_pair_id"]
        generation = pair["pair_generation"]
        state = self._materialize_pair_state(index, pair_id)
        generation_key = str(generation)
        generation_state = state["generations"].get(generation_key)
        expected_identity = {
            "schema_version": FINAL_TECHNICAL_INVALIDITY_SCHEMA,
            "reversal_pair_id": pair_id,
            "pair_generation": generation,
            "affected_attempt_key": pair["attempt_key"],
            "formal_run_number": pair["formal_run_number"],
            "reason_class": reason_class,
            "technical_evidence_ref": technical_evidence_ref,
            "technical_evidence_digest": technical_evidence_digest,
            "provenance_source": provenance_source,
        }
        if generation_state is not None and generation_state["state"] == "superseded":
            existing = generation_state["final_technical_invalidity"]
            comparable = {
                key: value for key, value in existing.items() if key != "committed_at"
            }
            if comparable != expected_identity and not self._partner_qc_failure_in_superseded_generation(
                existing, expected_identity
            ):
                raise ResearchProvenanceError(
                    "A superseded generation has conflicting final technical invalidity"
                )
            return deepcopy(existing)
        if generation_state is not None and generation_state["state"] == "accepted":
            raise ResearchProvenanceError("An accepted pair generation is immutable")
        if int(state["active_generation"]) != generation:
            raise ResearchProvenanceError(
                "Final technical invalidity does not target the active generation"
            )
        # once the first statistical analysis run exists, no pair is superseded.
        try:
            AnalysisStartGuard(self.root / "main" / ANALYSIS_STARTED_FILENAME).assert_rerecord_allowed()
        except AnalysisStartedError as exc:
            raise AnalysisStartedProvenanceError(str(exc)) from exc
        current = self._current_candidate(
            pair_id, generation, pair["formal_run_number"]
        )
        if current is None or not same_folder(current[0], attempt_dir):
            raise ResearchProvenanceError(
                "Final technical invalidity does not target the current candidate"
            )
        pair_key = _pair_key(pair_id, generation)
        if pair_key in index["accepted_pairs"] or any(
            entry.get("pair_acceptance_key") == pair_key
            for entry in index["accepted"].values()
        ):
            raise ResearchProvenanceError("Accepted pair provenance cannot be superseded")
        finality = {**expected_identity, "committed_at": _now()}
        state["generations"].setdefault(
            generation_key,
            {"state": "active", "final_technical_invalidity": None},
        )
        state["generations"][generation_key] = {
            "state": "superseded",
            "final_technical_invalidity": finality,
        }
        next_generation = generation + 1
        state["active_generation"] = next_generation
        state["generations"].setdefault(
            str(next_generation),
            {"state": "active", "final_technical_invalidity": None},
        )
        index["pending_pair_acceptance"].pop(pair_key, None)
        index["updated_at"] = finality["committed_at"]
        atomic_write_json(self.accepted_path, index)
        return deepcopy(finality)

    @always_full_rehash
    def _reconcile_qc_failed_attempt(self, attempt_dir: Path, qc: dict) -> dict:
        self._require_scientific_firewall(qc)
        qc_path = attempt_dir / "qc.json"
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            return self._apply_finality_locked(
                index,
                attempt_dir,
                reason_class="qc_failed",
                technical_evidence_ref=str(
                    qc_path.resolve(strict=False).relative_to(
                        (self.root / "main").resolve(strict=False)
                    )
                ),
                technical_evidence_digest=file_sha256(qc_path),
                provenance_source="immutable_operational_qc",
            )

    def _reconcile_committed_qc_failures_locked(
        self, index: dict, pair_id: str
    ) -> dict:
        generation = self._active_pair_generation(index, pair_id)
        for run_number in self._formal_runs_for_pair(pair_id):
            current = self._current_candidate(pair_id, generation, run_number)
            if current is None:
                continue
            attempt_dir, manifest = current
            qc_path = attempt_dir / "qc.json"
            if not qc_path.is_file():
                continue
            try:
                qc = json.loads(qc_path.read_text(encoding="utf-8"))
                validate_qc_record(qc, manifest=manifest)
            except (OSError, json.JSONDecodeError, ResearchProvenanceError) as exc:
                raise ResearchProvenanceError(
                    "Committed current-candidate QC is unreadable or invalid"
                ) from exc
            if qc["overall_status"] != "failed":
                continue
            self._require_scientific_firewall(qc)
            self._apply_finality_locked(
                index,
                attempt_dir,
                reason_class="qc_failed",
                technical_evidence_ref=str(qc_path.relative_to(self.root / "main")),
                technical_evidence_digest=file_sha256(qc_path),
                provenance_source="immutable_operational_qc",
            )
            return self.accepted_index()
        return index

    @always_full_rehash
    def reconcile_committed_qc_failures(self, reversal_pair_id: str) -> dict:
        """Close the durable-QC/pair-state crash window before reservation."""

        pair_id = str(reversal_pair_id).strip()
        if not pair_id:
            raise ResearchProvenanceError("Reversal-pair identity is required")
        with self._lock, registry_write_lock(self.accepted_path):
            return self._reconcile_committed_qc_failures_locked(
                self.accepted_index(), pair_id
            )

    @always_full_rehash
    def record_final_technical_invalidity(
        self,
        attempt_dir: str | Path,
        *,
        reason_class: str,
        technical_evidence_ref: str,
        technical_evidence_digest: str,
        recovery_paths_exhausted: bool,
        reconciliation_paths_exhausted: bool,
        finality_bound_to_attempt_generation: bool,
        scientific_output_firewall_clean: bool,
        evidence_irrecoverable: bool = False,
        criterion_final_rejection: bool = False,
    ) -> dict:
        """Record one strictly typed non-QC technical-finality transition."""

        reason = str(reason_class)
        reference = str(technical_evidence_ref).strip()
        digest = str(technical_evidence_digest).strip()
        if reason not in _NON_QC_FINALITY_REASONS:
            raise ResearchProvenanceError("Unsupported non-QC finality reason class")
        if not reference or not digest.startswith("sha256:"):
            raise ResearchProvenanceError("Immutable technical evidence identity is required")
        if any(token in reference.lower().replace("-", "_") for token in _SCIENTIFIC_OUTPUT_KEY_TOKENS):
            raise ResearchProvenanceError(
                "Scientific-output references cannot establish technical finality"
            )
        if not all(
            value is True
            for value in (
                recovery_paths_exhausted,
                reconciliation_paths_exhausted,
                finality_bound_to_attempt_generation,
                scientific_output_firewall_clean,
            )
        ):
            raise ResearchProvenanceError(
                "Non-QC finality requires exhausted recovery/reconciliation and clean binding"
            )
        if reason == "required_technical_evidence_irrecoverable":
            if evidence_irrecoverable is not True or criterion_final_rejection is not False:
                raise ResearchProvenanceError("Irrecoverable-evidence finality predicate is incomplete")
        elif criterion_final_rejection is not True or evidence_irrecoverable is not False:
            raise ResearchProvenanceError("Frozen-criterion finality predicate is incomplete")
        root = Path(attempt_dir)
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            finality = self._apply_finality_locked(
                index,
                root,
                reason_class=reason,
                technical_evidence_ref=reference,
                technical_evidence_digest=digest,
                provenance_source="strict_internal_technical_finality_api",
            )
            return {
                "final_technical_invalidity": finality,
                "active_generation": finality["pair_generation"] + 1,
            }

    @always_full_rehash
    def supersede_pair_generation_for_boundary_failure(
        self,
        attempt_dir: str | Path,
        *,
        technical_evidence_ref: str,
        technical_evidence_digest: str,
    ) -> dict:
        """Supersede a pair generation whose member failed its boundary scan.

        FR-01 (final freeze review) a Run whose own boundary
        contact post-scan failed can never be accepted, and BOTH Runs of its
        reversal pair are repeated. This records that as the same durable
        pair-generation supersession every other technical finality uses
        (``_apply_finality_locked``) the failed generation and every attempt
        in it are preserved for ever, the active generation moves to the next
        number, and the pair is re-collected through ordinary admission. It is
        idempotent for identical evidence and refuses an accepted pair.

        This adds one reason class (``boundary_contact_scan_failed``); it
        decides no QC threshold -- the boundary verdict it cites was already
        judged by ``ProtocolRunManager``.
        """

        reference = str(technical_evidence_ref).strip()
        digest = str(technical_evidence_digest).strip()
        if not reference or not digest.startswith("sha256:"):
            raise ResearchProvenanceError("Immutable boundary-block evidence identity is required")
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            return self._apply_finality_locked(
                index,
                Path(attempt_dir),
                reason_class=BOUNDARY_CONTACT_FINALITY_REASON,
                technical_evidence_ref=reference,
                technical_evidence_digest=digest,
                provenance_source="boundary_contact_block_recovery",
            )

    @always_full_rehash
    def supersede_pair_generation_for_sd_unusable(
        self,
        attempt_dir: str | Path,
        *,
        technical_evidence_ref: str,
        technical_evidence_digest: str,
    ) -> dict:
        """Supersede a pair generation because a member's SD file is missing or unusable.

        Same durable supersession as every other technical finality: the failed generation and its
        attempts are kept, the active generation moves on, an accepted pair is refused, and it is
        idempotent for identical evidence. No limit on how many times a pair may be superseded.
        """

        reference = str(technical_evidence_ref).strip()
        digest = str(technical_evidence_digest).strip()
        if not reference or not digest.startswith("sha256:"):
            raise ResearchProvenanceError("Immutable SD-unusable evidence identity is required")
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            return self._apply_finality_locked(
                index,
                Path(attempt_dir),
                reason_class=SD_FILE_UNUSABLE_FINALITY_REASON,
                technical_evidence_ref=reference,
                technical_evidence_digest=digest,
                provenance_source="operator_sd_file_unusable_button",
            )

    @always_full_rehash
    def supersede_pair_generation_for_interruption(
        self,
        attempt_dir: str | Path,
        *,
        technical_evidence_ref: str,
        technical_evidence_digest: str,
    ) -> dict:
        """Supersede a pair generation because the pair was interrupted after its first Run ended.

        ``attempt_dir`` is the FIRST (odd) Run's current attempt, which is kept as a superseded attempt. Same
        durable supersession as every other technical finality: the generation and every attempt in it are
        kept, the active generation moves on, an accepted pair is refused, it is idempotent for identical
        evidence, and it is refused once the first statistical analysis exists.
        """

        reference = str(technical_evidence_ref).strip()
        digest = str(technical_evidence_digest).strip()
        if not reference or not digest.startswith("sha256:"):
            raise ResearchProvenanceError("Immutable pair-restart evidence identity is required")
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            return self._apply_finality_locked(
                index,
                Path(attempt_dir),
                reason_class=PAIR_INTERRUPTED_FINALITY_REASON,
                technical_evidence_ref=reference,
                technical_evidence_digest=digest,
                provenance_source="system_pair_interrupted_restart",
            )

    def pair_identity_for_attempt(self, attempt_dir: str | Path) -> dict:
        """Public read of an attempt's pair identity (pair id, generation, attempt key, Run number)."""

        return dict(_pair_identity(self.load(Path(attempt_dir))))

    def accepted_run_count(self) -> int:
        """How many of the formal Runs in the slot pool (1-24) are accepted (a set test, as
        collection completion uses).

        The pool stays 24 (PM pm162). Where this gates the analysis it is compared with the
        Main planned Run count (``eeg.pair_rerecord.main_analysis_gate``): an accepted Run
        beyond the planned slots makes the count differ, and the analysis is refused.
        """

        numbers = set()
        for entry in self.accepted_index()["accepted"].values():
            try:
                numbers.add(int(entry["formal_run_number"]))
            except (KeyError, TypeError, ValueError):
                continue
        return len(numbers & set(range(1, main_slot_pool_count() + 1)))

    def pair_generation_disposition(self, pair_id: str, generation: int) -> dict:
        """Read-only disposition of one pair generation (FR-01).

        ``{"state": "active"|"superseded"|"accepted"|"unknown",
        "active_generation": int, "reason_class": str|None,
        "active_generation_state": str|None}``.
        """

        state = self.accepted_index()["pair_states"].get(pair_id)
        if state is None:
            return {"state": "unknown", "active_generation": 1, "reason_class": None,
                    "active_generation_state": None}
        item = state["generations"].get(str(int(generation)))
        active = int(state["active_generation"])
        finality = (item or {}).get("final_technical_invalidity")
        return {
            "state": (item or {}).get("state", "unknown"),
            "active_generation": active,
            "reason_class": finality.get("reason_class") if isinstance(finality, dict) else None,
            "active_generation_state": (state["generations"].get(str(active)) or {}).get("state"),
        }

    def boundary_recovery_generations(self) -> list[dict]:
        """Every pair generation superseded by a failed boundary scan (read-only).

        Each row carries the pair's *current* ``active_generation`` and that
        generation's state, so a reader can tell whether the repeat is still
        outstanding, without any live in-memory state.
        """

        rows = []
        for pair_id, state in self.accepted_index()["pair_states"].items():
            active = int(state["active_generation"])
            for key, generation in state["generations"].items():
                finality = generation.get("final_technical_invalidity")
                if (
                    generation["state"] == "superseded"
                    and isinstance(finality, dict)
                    and finality.get("reason_class") == BOUNDARY_CONTACT_FINALITY_REASON
                ):
                    rows.append({
                        "reversal_pair_id": pair_id,
                        "superseded_generation": int(key),
                        "active_generation": active,
                        "active_generation_state": state["generations"][str(active)]["state"],
                        "affected_attempt_key": finality["affected_attempt_key"],
                        "formal_run_number": finality["formal_run_number"],
                        "technical_evidence_ref": finality["technical_evidence_ref"],
                        "technical_evidence_digest": finality["technical_evidence_digest"],
                        "committed_at": finality["committed_at"],
                    })
        rows.sort(key=lambda row: (str(row["committed_at"]), row["reversal_pair_id"]))
        return rows

    def _validate_acceptance_member(
        self, member: dict, *, require_current: bool, trust_unchanged_files: bool | None = None
    ) -> tuple[Path, dict, dict]:
        if set(member) != _ACCEPTANCE_MEMBER_KEYS:
            raise ResearchProvenanceError("Pair acceptance member has an unsupported schema")
        _reject_scientific_output(member["required_authorities"])
        if any(
            token in str(member["reason"]).lower().replace("-", "_").replace(" ", "_")
            for token in _SCIENTIFIC_OUTPUT_KEY_TOKENS
        ):
            raise ResearchProvenanceError(
                "Scientific-output rationale is prohibited from pair provenance"
            )
        unsigned = {
            key: value
            for key, value in member.items()
            if key != "acceptance_evidence_digest"
        }
        if canonical_json_sha256(unsigned) != member["acceptance_evidence_digest"]:
            raise ResearchProvenanceError("Pair acceptance evidence digest mismatch")
        run_number = int(member["formal_run_number"])
        run = human_run_id(run_number)
        attempt = str(member["attempt_id"])
        root = self.root / "main" / run / attempt
        manifest = self.load(root)
        pair = _pair_identity(manifest)
        expected_pair_key = _pair_key(
            pair["reversal_pair_id"], pair["pair_generation"]
        )
        expected_raw = [
            {
                "relative_path": item["relative_path"],
                "byte_size": item["byte_size"],
                "sha256": item["sha256"],
            }
            for item in manifest["operational_metadata"]["raw_files"]
        ]
        if (
            member["run_id"] != run
            or member["attempt_key"] != pair["attempt_key"]
            or member["reversal_pair_id"] != pair["reversal_pair_id"]
            or int(member["pair_generation"]) != pair["pair_generation"]
            or member["reversal_role"] != pair["reversal_role"]
            or member["pair_acceptance_key"] != expected_pair_key
            or member["run_manifest_ref"] != f"{run}/{attempt}/run_manifest.json"
            or member["qc_ref"] != f"{run}/{attempt}/qc.json"
            or member["run_manifest_sha256"] != _file_digest(root / "run_manifest.json", trust_unchanged_files)
            or member["raw_checksums"] != expected_raw
            or member["scientifically_usable"] is not True
            or not str(member["operator_identity"]).strip()
            or not str(member["reason"]).strip()
        ):
            raise ResearchProvenanceError(
                "Pair acceptance member contradicts immutable attempt provenance"
            )
        if require_current:
            current = self._current_candidate(
                pair["reversal_pair_id"], pair["pair_generation"], run_number
            )
            if current is None or not same_folder(current[0], root):
                raise ResearchProvenanceError(
                    "Pair acceptance member is not the current slot candidate"
                )
        qc_path = root / "qc.json"
        try:
            qc = json.loads(qc_path.read_text(encoding="utf-8"))
            validate_qc_record(qc, manifest=manifest)
        except (OSError, json.JSONDecodeError, ResearchProvenanceError) as exc:
            raise ResearchProvenanceError("Pair acceptance QC is unreadable or invalid") from exc
        self._require_scientific_firewall(qc)
        if (
            qc["overall_status"] != "passed"
            or _file_digest(qc_path, trust_unchanged_files) != member["qc_evidence_digest"]
            or qc["required_authorities"] != member["required_authorities"]
            or manifest["operational_metadata"]["disposition"] != "qc_passed"
        ):
            raise ResearchProvenanceError(
                "Pair acceptance member is not bound to immutable passed QC"
            )
        verify_raw_inventory(root, manifest, trust_unchanged_files=trust_unchanged_files)
        return root, manifest, qc

    def _validate_pair_index(self, value: dict, *, trust_unchanged_files: bool | None = None) -> None:
        pair_states = value["pair_states"]
        pending = value["pending_pair_acceptance"]
        accepted_pairs = value["accepted_pairs"]
        for pair_id, state in pair_states.items():
            if set(state) != {"reversal_pair_id", "active_generation", "generations"}:
                raise ResearchProvenanceError("Pair state has an unsupported schema")
            if state["reversal_pair_id"] != pair_id or not pair_id:
                raise ResearchProvenanceError("Pair-state identity mismatch")
            active = int(state["active_generation"])
            generations = state["generations"]
            if active < 1 or not isinstance(generations, dict) or str(active) not in generations:
                raise ResearchProvenanceError("Pair-state active generation is invalid")
            for key, generation_state in generations.items():
                if str(int(key)) != key or int(key) < 1:
                    raise ResearchProvenanceError("Pair generation key is not canonical")
                if set(generation_state) != {"state", "final_technical_invalidity"}:
                    raise ResearchProvenanceError("Pair generation state is malformed")
                status = generation_state["state"]
                finality = generation_state["final_technical_invalidity"]
                if status not in {"active", "superseded", "accepted"}:
                    raise ResearchProvenanceError("Pair generation state is unsupported")
                if status == "superseded":
                    required = {
                        "schema_version", "reversal_pair_id", "pair_generation",
                        "affected_attempt_key", "formal_run_number", "reason_class",
                        "technical_evidence_ref", "technical_evidence_digest",
                        "committed_at", "provenance_source",
                    }
                    if not isinstance(finality, dict) or set(finality) != required:
                        raise ResearchProvenanceError("Final technical invalidity is malformed")
                    if (
                        finality["schema_version"] != FINAL_TECHNICAL_INVALIDITY_SCHEMA
                        or finality["reversal_pair_id"] != pair_id
                        or int(finality["pair_generation"]) != int(key)
                        or not str(finality["technical_evidence_digest"]).startswith("sha256:")
                    ):
                        raise ResearchProvenanceError("Final technical invalidity identity mismatch")
                elif finality is not None:
                    raise ResearchProvenanceError(
                        "Only a superseded generation may carry final invalidity"
                    )
            active_status = generations[str(active)]["state"]
            if active_status not in {"active", "accepted"}:
                raise ResearchProvenanceError("Pair active generation is already superseded")

        for key, staged in pending.items():
            if set(staged) != _ACCEPTANCE_MEMBER_KEYS | {
                "schema_version", "staged_at"
            }:
                raise ResearchProvenanceError("Pending pair acceptance is malformed")
            if staged["schema_version"] != PENDING_PAIR_ACCEPTANCE_SCHEMA:
                raise ResearchProvenanceError("Pending pair acceptance schema mismatch")
            member = {field: staged[field] for field in _ACCEPTANCE_MEMBER_KEYS}
            if (
                key != member["pair_acceptance_key"]
                or member["reversal_role"] != "odd_primary"
                or int(member["formal_run_number"]) % 2 != 1
                or key in accepted_pairs
            ):
                raise ResearchProvenanceError("Pending pair acceptance identity is contradictory")
            state = pair_states.get(member["reversal_pair_id"])
            if (
                state is None
                or int(state["active_generation"]) != int(member["pair_generation"])
                or state["generations"][str(member["pair_generation"])]["state"] != "active"
            ):
                raise ResearchProvenanceError("Pending pair acceptance is stale or superseded")
            self._validate_acceptance_member(
                member, require_current=True, trust_unchanged_files=trust_unchanged_files
            )

        for key, pair in accepted_pairs.items():
            required = {
                "schema_version", "reversal_pair_id", "pair_generation", "members",
                "scientifically_usable", "accepted_at", "provenance_source",
            }
            if set(pair) != required or pair["schema_version"] != ACCEPTED_PAIR_SCHEMA:
                raise ResearchProvenanceError("Accepted pair object is malformed")
            if (
                key != _pair_key(pair["reversal_pair_id"], pair["pair_generation"])
                or pair["scientifically_usable"] is not True
                or pair["provenance_source"] != "accepted_attempts_atomic_pair_commit"
                or key in pending
                or not isinstance(pair["members"], list)
                or len(pair["members"]) != 2
            ):
                raise ResearchProvenanceError("Accepted pair identity is contradictory")
            members = pair["members"]
            if any(set(member) != _ACCEPTANCE_MEMBER_KEYS for member in members):
                raise ResearchProvenanceError("Accepted pair member is malformed")
            roles = {member["reversal_role"] for member in members}
            runs = sorted(int(member["formal_run_number"]) for member in members)
            if roles != _PAIR_ROLES or runs[1] != runs[0] + 1 or runs[0] % 2 != 1:
                raise ResearchProvenanceError("Accepted pair members are not complementary")
            state = pair_states.get(pair["reversal_pair_id"])
            if (
                state is None
                or int(state["active_generation"]) != int(pair["pair_generation"])
                or state["generations"][str(pair["pair_generation"])]["state"] != "accepted"
            ):
                raise ResearchProvenanceError("Accepted pair state is not immutable/final")
            for member in members:
                self._validate_acceptance_member(
                    member, require_current=False, trust_unchanged_files=trust_unchanged_files
                )
                entry = value["accepted"].get(member["run_id"])
                if entry is None:
                    raise ResearchProvenanceError(
                        "Accepted pair would leave a one-member accepted state"
                    )
                projected = {field: entry[field] for field in _ACCEPTANCE_MEMBER_KEYS}
                if projected != member or entry.get("accepted_at") != pair["accepted_at"]:
                    raise ResearchProvenanceError("Accepted pair/member projection mismatch")

        for run, entry in value["accepted"].items():
            if "pair_acceptance_key" not in entry:
                continue
            if set(entry) != _ACCEPTANCE_MEMBER_KEYS | {"accepted_at"}:
                raise ResearchProvenanceError("Pair accepted entry is malformed")
            pair = accepted_pairs.get(entry["pair_acceptance_key"])
            if pair is None or not any(
                member["run_id"] == run
                and member["acceptance_evidence_digest"]
                == entry["acceptance_evidence_digest"]
                for member in pair["members"]
            ):
                raise ResearchProvenanceError(
                    "Historical accepted-one-member contradiction detected"
                )

    def accepted_index(self, *, trust_unchanged_files: bool | None = None) -> dict:
        """The validated accepted-attempt authority. Default: every manifest, QC and raw file is re-hashed (a
        decision point). ``trust_unchanged_files=True`` (or inside ``trusting_unchanged_files``) is for display-only
        reads (D-19; ``eeg/contracts/digest_reverification.py`` lines 9-20): a file whose identity is unchanged
        keeps the digest computed before; a changed file is re-hashed and a mismatch still raises. pm622: inside one
        computation (``hash_each_file_once``; every decision point and display read is one) the validated index is
        reused while every file it was computed from keeps its identity, and each raw file is hashed once."""

        if not self.accepted_path.exists():
            return self._new_accepted_index()
        memo = current_call_memo()
        ledger_identity = file_identity_or_none(self.accepted_path) if memo is not None else None
        try:
            value = json.loads(self.accepted_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResearchProvenanceError("Accepted-attempt authority is unreadable") from exc
        if value.get("schema_version") != ACCEPTED_ATTEMPTS_SCHEMA or value.get("experiment_id") != "experiment1" or not isinstance(value.get("accepted"), dict):
            raise ResearchProvenanceError("Accepted-attempt authority has an unsupported schema")
        pair_fields = {
            "pair_state_schema_version", "pair_states",
            "pending_pair_acceptance", "accepted_pairs",
        }
        present_pair_fields = pair_fields & set(value)
        if present_pair_fields and present_pair_fields != pair_fields:
            raise ResearchProvenanceError("Accepted pair-state surface is incomplete")
        if not present_pair_fields:
            value.update({
                "pair_state_schema_version": PAIR_STATE_SCHEMA,
                "pair_states": {},
                "pending_pair_acceptance": {},
                "accepted_pairs": {},
            })
        if (
            value["pair_state_schema_version"] != PAIR_STATE_SCHEMA
            or not isinstance(value["pair_states"], dict)
            or not isinstance(value["pending_pair_acceptance"], dict)
            or not isinstance(value["accepted_pairs"], dict)
        ):
            raise ResearchProvenanceError("Accepted pair-state surface is malformed")
        memo_key = inputs = None
        if memo is not None:
            memo_key = ("accepted_index", str(self.accepted_path.resolve(strict=False)), _effective_trust(trust_unchanged_files))
            inputs = self._accepted_index_inputs(value, ledger_identity)
            cached = memo.value(memo_key)
            if inputs is not None and cached is not None and cached[0] == inputs:
                return deepcopy(cached[1])
        for run, entry in value["accepted"].items():
            try:
                attempt = str(entry["attempt_id"])
                root = self.root / "main" / run / attempt
                manifest_path = root / "run_manifest.json"
                manifest = self.load(root)
                identity = manifest["scientific_identity"]
                expected_raw = [
                    {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
                    for item in manifest["operational_metadata"]["raw_files"]
                ]
                excluded = {"acceptance_evidence_digest"}
                if "pair_acceptance_key" in entry:
                    excluded.add("accepted_at")
                unsigned = {key: item for key, item in entry.items() if key not in excluded}
                if (
                    identity["run_id"] != run
                    or identity["attempt_id"] != attempt
                    or entry["run_manifest_ref"] != f"{run}/{attempt}/run_manifest.json"
                    or entry["qc_ref"] != f"{run}/{attempt}/qc.json"
                    or _file_digest(manifest_path, trust_unchanged_files) != entry["run_manifest_sha256"]
                    or expected_raw != entry["raw_checksums"]
                    or canonical_json_sha256(unsigned) != entry["acceptance_evidence_digest"]
                ):
                    raise ResearchProvenanceError("Accepted-attempt authority disagrees with its Run manifest")
            except (KeyError, OSError, TypeError, ValueError) as exc:
                if isinstance(exc, ResearchProvenanceError):
                    raise
                raise ResearchProvenanceError("Accepted-attempt authority entry is malformed") from exc
        self._validate_pair_index(value, trust_unchanged_files=trust_unchanged_files)
        if memo is not None and inputs is not None:
            memo.remember_value(memo_key, (inputs, deepcopy(value)))
        return value

    def _accepted_index_inputs(self, value: dict, ledger_identity: tuple | None) -> tuple | None:
        """pm622 call memo: the identity (path, dev, inode, size, mtime_ns, ctime_ns) of every file validating
        ``value`` reads -- the ledger, each accepted / pending / pair member's manifest, QC record and raw files,
        and every attempt manifest of a pending member's Run (the current-candidate check). Taken before the
        validation reads them, so a file changed meanwhile never matches. Within one computation an unchanged
        set gives the same validated index; any change validates again. None (no memo) if it cannot be listed."""

        try:
            paths: set[Path] = set()

            def member(run: str, attempt: str, raws) -> Path:
                root = self.root / "main" / run / str(attempt)
                paths.update((root / "run_manifest.json", root / "qc.json"))
                paths.update(root / str(item["relative_path"]) for item in raws)
                return root

            for run, entry in value["accepted"].items():
                member(str(run), entry["attempt_id"], entry.get("raw_checksums") or [])
            for staged in value["pending_pair_acceptance"].values():
                root = member(human_run_id(int(staged["formal_run_number"])), staged["attempt_id"], staged["raw_checksums"])
                paths.update(path / "run_manifest.json" for path in root.parent.glob("attempt_*"))
            for pair in value["accepted_pairs"].values():
                for item in pair["members"]:
                    member(human_run_id(int(item["formal_run_number"])), item["attempt_id"], item["raw_checksums"])
            files = tuple(sorted((str(path), file_identity_or_none(path)) for path in paths))
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            return None
        return (ledger_identity, files)

    def _build_acceptance_member(
        self,
        attempt_dir: Path,
        *,
        operator_identity: str,
        reason: str,
        required_authorities: dict,
    ) -> dict:
        manifest = self.load(attempt_dir)
        identity = manifest["scientific_identity"]
        metadata = manifest["operational_metadata"]
        if identity["purpose"] != "MAIN_EXPERIMENT" or not identity["eligible_for_main_acceptance"]:
            raise ResearchProvenanceError("A non-Main attempt cannot be accepted")
        pair = _pair_identity(manifest)
        if metadata["disposition"] != "qc_passed":
            raise ResearchProvenanceError("Only an attempt with passed QC may be accepted")
        qc_path = attempt_dir / metadata["qc_ref"]
        try:
            qc = json.loads(qc_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResearchProvenanceError("QC record is missing or unreadable") from exc
        validate_qc_record(qc, manifest=manifest)
        self._require_scientific_firewall(qc)
        if qc["overall_status"] != "passed":
            raise ResearchProvenanceError("Only passed QC may be accepted")
        verify_raw_inventory(attempt_dir, manifest)
        roles = {item["role"] for item in metadata["raw_files"]}
        if not {"wireless", "sd"}.issubset(roles):
            raise ResearchProvenanceError(
                "Acceptance requires checksummed Wireless and original SD raw inputs"
            )
        if qc["required_authorities"] != required_authorities or not required_authorities:
            raise ResearchProvenanceError("Approved required authorities do not match QC")
        _reject_scientific_output(required_authorities)
        if any(
            token in reason.lower().replace("-", "_").replace(" ", "_")
            for token in _SCIENTIFIC_OUTPUT_KEY_TOKENS
        ):
            raise ResearchProvenanceError(
                "Scientific-output rationale is prohibited from pair provenance"
            )
        current = self._current_candidate(
            pair["reversal_pair_id"],
            pair["pair_generation"],
            pair["formal_run_number"],
        )
        if current is None or not same_folder(current[0], attempt_dir):
            raise ResearchProvenanceError("Attempt is not the current pair-generation candidate")
        run = pair["run_id"]
        attempt = pair["attempt_id"]
        member = {
            "attempt_id": attempt,
            "attempt_key": pair["attempt_key"],
            "run_id": run,
            "formal_run_number": pair["formal_run_number"],
            "reversal_pair_id": pair["reversal_pair_id"],
            "pair_generation": pair["pair_generation"],
            "reversal_role": pair["reversal_role"],
            "pair_acceptance_key": _pair_key(
                pair["reversal_pair_id"], pair["pair_generation"]
            ),
            "qc_ref": f"{run}/{attempt}/qc.json",
            "qc_evidence_digest": file_sha256(qc_path),
            "run_manifest_ref": f"{run}/{attempt}/run_manifest.json",
            "run_manifest_sha256": file_sha256(attempt_dir / "run_manifest.json"),
            "raw_checksums": deepcopy(qc["raw_checksums"]),
            "operator_identity": operator_identity,
            "reason": reason,
            "required_authorities": deepcopy(required_authorities),
            "scientifically_usable": True,
        }
        member["acceptance_evidence_digest"] = canonical_json_sha256(member)
        return member

    @staticmethod
    def _expected_acceptance_run(index: dict, planned: int | None = None) -> int | None:
        """The authoritative next acceptance slot, bounded by the planned Main Run count
        (PM pm162; the slot pool, 24, when ``planned`` is ``None``)."""

        pending = list(index["pending_pair_acceptance"].values())
        if len(pending) > 1:
            raise ResearchProvenanceError("Multiple pending pair acceptances are contradictory")
        if pending:
            return int(pending[0]["formal_run_number"]) + 1
        accepted_runs = set(index["accepted"])
        last = int(planned) if planned is not None else main_slot_pool_count()
        return next(
            (
                number
                for number in range(1, last + 1)
                if human_run_id(number) not in accepted_runs
            ),
            None,
        )

    def _recorded_planned_run_count(self) -> int | None:
        """Defence in depth (PM pm162): the Main planned Run count the booked study-state
        record in this data root carries; ``None`` (the pool bound) before booking or when the
        record cannot be read here (the study-state gate refuses that case itself). Never reads
        the study configuration."""

        from eeg.run_count import recorded_main_planned_run_count  # lazy: avoids a cycle

        try:
            return recorded_main_planned_run_count(self.data_root)
        except Exception:  # noqa: BLE001 -- a bound only; never looser than the pool
            return None

    @always_full_rehash
    def accept(
        self,
        attempt_dir: str | Path,
        *,
        operator_identity: str,
        reason: str,
        required_authorities: dict,
    ) -> dict:
        root = Path(attempt_dir)
        if not operator_identity.strip() or not reason.strip():
            raise ResearchProvenanceError("Acceptance requires an operator and reason")
        with self._lock, registry_write_lock(self.accepted_path):
            index = self.accepted_index()
            member = self._build_acceptance_member(
                root,
                operator_identity=operator_identity,
                reason=reason,
                required_authorities=required_authorities,
            )
            pair_id = member["reversal_pair_id"]
            generation = int(member["pair_generation"])
            pair_key = member["pair_acceptance_key"]
            accepted_pair = index["accepted_pairs"].get(pair_key)
            if accepted_pair is not None:
                if member not in accepted_pair["members"]:
                    raise ResearchProvenanceError(
                        "Accepted pair replay conflicts with immutable provenance"
                    )
                return {
                    "pair_acceptance_state": "accepted_pair",
                    "attempt": self.state(root),
                    "accepted_pair": deepcopy(accepted_pair),
                    "idempotent_replay": True,
                }
            state = self._materialize_pair_state(index, pair_id)
            if (
                int(state["active_generation"]) != generation
                or state["generations"].get(str(generation), {}).get("state") != "active"
            ):
                raise ResearchProvenanceError("Attempt belongs to a stale or superseded generation")
            staged = index["pending_pair_acceptance"].get(pair_key)
            if member["reversal_role"] == "odd_primary" and staged is not None:
                existing_member = {
                    field: staged[field] for field in _ACCEPTANCE_MEMBER_KEYS
                }
                if existing_member != member:
                    raise ResearchProvenanceError(
                        "Pending pair acceptance replay conflicts with immutable evidence"
                    )
                return {
                    "pair_acceptance_state": "pending_partner",
                    "attempt": self.state(root),
                    "pending_pair_acceptance": deepcopy(staged),
                    "partner_formal_run_number": int(member["formal_run_number"]) + 1,
                    "idempotent_replay": True,
                }
            expected_run = self._expected_acceptance_run(
                index, self._recorded_planned_run_count()
            )
            if expected_run != int(member["formal_run_number"]):
                raise ResearchProvenanceError(
                    "Attempt is not the authoritative current pair-acceptance slot"
                )
            if member["reversal_role"] == "odd_primary":
                if index["pending_pair_acceptance"]:
                    raise ResearchProvenanceError("Another pair already has pending acceptance")
                staged = {
                    "schema_version": PENDING_PAIR_ACCEPTANCE_SCHEMA,
                    "staged_at": _now(),
                    **deepcopy(member),
                }
                index["pending_pair_acceptance"][pair_key] = staged
                index["updated_at"] = staged["staged_at"]
                atomic_write_json(self.accepted_path, index)
                return {
                    "pair_acceptance_state": "pending_partner",
                    "attempt": self.state(root),
                    "pending_pair_acceptance": deepcopy(staged),
                    "partner_formal_run_number": int(member["formal_run_number"]) + 1,
                    "idempotent_replay": False,
                }
            if staged is None:
                raise ResearchProvenanceError(
                    "Second pair member cannot be accepted without its exact pending partner"
                )
            first = {field: staged[field] for field in _ACCEPTANCE_MEMBER_KEYS}
            if (
                first["reversal_pair_id"] != pair_id
                or int(first["pair_generation"]) != generation
                or first["reversal_role"] != "odd_primary"
                or int(first["formal_run_number"]) + 1
                != int(member["formal_run_number"])
            ):
                raise ResearchProvenanceError("Pending pair member is not complementary")
            first_root, _first_manifest, _first_qc = self._validate_acceptance_member(
                first, require_current=True
            )
            if same_folder(first_root, root):
                raise ResearchProvenanceError("Pair members cannot share one attempt")
            for candidate in (first, member):
                if candidate["run_id"] in index["accepted"]:
                    raise ResearchProvenanceError(
                        "Pair commit would overwrite an accepted formal slot"
                    )
            accepted_at = _now()
            members = sorted(
                [deepcopy(first), deepcopy(member)],
                key=lambda item: int(item["formal_run_number"]),
            )
            pair_object = {
                "schema_version": ACCEPTED_PAIR_SCHEMA,
                "reversal_pair_id": pair_id,
                "pair_generation": generation,
                "members": members,
                "scientifically_usable": True,
                "accepted_at": accepted_at,
                "provenance_source": "accepted_attempts_atomic_pair_commit",
            }
            for accepted_member in members:
                entry = deepcopy(accepted_member)
                entry["accepted_at"] = accepted_at
                index["accepted"][accepted_member["run_id"]] = entry
            index["accepted_pairs"][pair_key] = pair_object
            state["generations"][str(generation)] = {
                "state": "accepted",
                "final_technical_invalidity": None,
            }
            index["pending_pair_acceptance"].pop(pair_key)
            index["updated_at"] = accepted_at
            # One locked atomic replacement commits both member projections,
            # immutable pair provenance, generation finality, and pending removal.
            atomic_write_json(self.accepted_path, index)
            return {
                "pair_acceptance_state": "accepted_pair",
                "attempt": self.state(root),
                "accepted_pair": deepcopy(pair_object),
                "accepted_entries": {
                    member["run_id"]: deepcopy(index["accepted"][member["run_id"]])
                    for member in members
                },
                "idempotent_replay": False,
            }

    def find_main_attempt(self, run_id: str, attempt_id: str | None = None) -> Path:
        run = str(run_id)
        root = self.root / "main" / run
        if attempt_id:
            requested = str(attempt_id)
            parse_attempt_id(requested)
            candidate = root / requested
            if candidate.is_dir() and is_simple_run_manifest(candidate):
                return candidate
        candidates = []
        for path in root.glob("attempt_*"):
            try:
                parse_attempt_id(path.name)
            except ResearchProvenanceError:
                continue
            if path.is_dir() and is_simple_run_manifest(path):
                candidates.append(path)
        if len(candidates) != 1:
            raise ResearchProvenanceError("Main attempt is not uniquely identifiable")
        return candidates[0]


__all__ = [
    "ACCEPTED_ATTEMPTS_SCHEMA", "EXPECTED_CHANNELS", "EXPECTED_SAMPLE_RATES",
    "QC_SCHEMA", "RUN_MANIFEST_SCHEMA", "RETRYABLE_DISPOSITIONS",
    "ResearchProvenanceError", "ResearchProvenanceStore", "attempt_key",
    "human_attempt_id", "human_run_id", "is_simple_run_manifest", "parse_attempt_id",
    "validate_qc_record", "validate_run_manifest", "verify_raw_inventory",
]
