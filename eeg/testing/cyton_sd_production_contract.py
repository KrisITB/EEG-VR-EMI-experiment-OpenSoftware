"""Persisted real-hardware Cyton+Daisy SD production-contract diagnostic."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from eeg.acquisition.io import atomic_write_json
from eeg.operational_notifications import NotificationEvent
from eeg.acquisition.openbci_sd import (
    normalize_openbci_sd_events,
    parse_openbci_cyton_daisy_sd,
)
from eeg.acquisition.semantic_markers import (
    CYTON_MARKER_COMMAND_PREFIX,
    SemanticMarkerTransmitter,
)
from eeg.contracts.acquisition import DEFAULT_SEMANTIC_FRAME_RETRY_POLICY
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_command_response import CytonStoppedCommandError, response_is_framed
from eeg.sd_card import SD_COMMANDS
from eeg.source_identity import (
    BackendBootIdentity,
    RepositorySourceIdentity,
    STALE_SOURCE_CLASSIFICATION,
    capture_backend_boot_identity,
    evaluate_hardware_source_identity,
    normalize_backend_boot_identity,
    normalize_repository_source_identity,
    read_repository_source_identity,
)
from emulators.run_signature_matching import build_host_run_marker_manifest
from emulators.sd_host_alignment import AlignmentThresholds, align_normalized_events
from emulators.semantic_event_normalization import (
    MarkerByteObservation,
    SourcePath,
    normalize_marker_observations,
)
from emulators.semantic_marker_codec import (
    ConditionIdentity,
    FrameType,
    SAFE_MARKER_ALPHABET,
    SEMANTIC_MARKER_CODEC_VERSION,
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    encode_frame,
)
from emulators.semantic_transmission import DEFAULT_SEMANTIC_TRANSMISSION_TIMING

from .cyton_sd_contract_oracle import (
    EXPECTED_MANIFEST_SCHEMA,
    ORACLE_POLICY_VERSION,
    validate_raw_sd_bytes,
)


STATUS_SCHEMA = "cyton_sd_production_contract_status.v1"
RESULT_SCHEMA = "cyton_sd_production_contract_validation.v1"
EVIDENCE_AUTHORITY = "TECHNICAL_VALIDATION_QC_ONLY"
TEST_POLICY_VERSION = "experiment1_cyton_sd_production_contract_real_hardware.v1"
SD_DURATION = "1hr"
SD_COMMAND = SD_COMMANDS[SD_DURATION]
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
# Cyton's firmware increments the two-character filename suffix in hexadecimal
# (OBCI_00.TXT through OBCI_FF.TXT), not decimal.
OBCI_FILENAME = re.compile(r"^OBCI_[0-9A-F]{2}\.TXT$", re.IGNORECASE)

ACTIVE_STATES = {
    "PREFLIGHT",
    "RUNNING",
    "SAFE_STOPPING",
    "VALIDATING_RAW_SD",
    "VALIDATING_PRODUCTION_PATH",
}
UNFINISHED_STATES = ACTIVE_STATES | {"AWAITING_SD_UPLOAD"}
TERMINAL_STATES = {"PASS", "FAIL", "ABORTED", "ERROR"}



def _is_expected_phase_a_run(diagnostic, manifest) -> bool:
    """phase A is a deliberate non-frame alphabet sweep at marker offset 0.

    The decoder now names every run of marker bytes outside a valid frame; the
    phase A bytes are exactly such a run by design, so that one diagnostic
    (offset 0, exactly the phase A byte count) is expected. Any other
    diagnostic, including a dropped run of a different size, still fails parity.
    """

    phase_a_count = len(manifest["phase_a"]["marker_bytes"])
    return (
        getattr(diagnostic.kind, "value", diagnostic.kind) == "dropped_marker_bytes"
        and diagnostic.marker_offset == 0
        and diagnostic.detail.startswith(f"short or dropped frame: {phase_a_count} marker bytes ")
        and "0 frame start(s) dropped" in diagnostic.detail
    )

class ContractAborted(RuntimeError):
    pass


@dataclass(frozen=True)
class ContractRunPolicy:
    target_duration_s: float = 210.0
    leading_quiet_s: float = 5.0
    phase_separation_s: float = 5.0
    semantic_event_cadence_s: float = 10.0
    close_delay_s: float = 2.0
    sample_rate_tolerance_fraction: float = 0.05
    expected_sample_rate_hz: float = 250.0
    expected_channel_count: int = 16
    mode_before: str = "experiment1_normal_configuration"
    mode_during: str = "marker_mode_/4_aux1"
    software_test_only: bool = False
    known_ineligible_firmware_versions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.software_test_only and not 180.0 <= self.target_duration_s <= 240.0:
            raise ValueError("real-hardware policy must target three to four minutes")
        if not self.software_test_only and self.semantic_event_cadence_s < 10.0:
            raise ValueError("semantic diagnostic cadence must remain at least ten seconds")
        if self.target_duration_s <= 0 or self.semantic_event_cadence_s < 0:
            raise ValueError("diagnostic timing values must be nonnegative")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(bytes(raw)).hexdigest()


def _frame_manifest(frame, *, attempt_number: int) -> dict:
    encoded = encode_frame(frame)
    return {
        "attempt_number": int(attempt_number),
        "protocol_version": int(frame.protocol_version),
        "frame_type": frame.frame_type.name,
        "frame_type_code": int(frame.frame_type),
        "semantic_event_id": int(frame.semantic_event_id),
        "payload_hex": frame.payload.hex(),
        "encoded_marker_bytes": list(encoded.marker_bytes),
        "checksum": int(encoded.checksum),
    }


def build_expected_transmission_manifest(
    *,
    validation_id: str,
    diagnostic_run_id: str,
    firmware_identity: Mapping,
    board_identity: Mapping,
    source_git_commit: str,
    policy: ContractRunPolicy,
) -> tuple[dict, tuple]:
    """Build the immutable pre-run manifest from the production frame builder."""

    transmitter = SemanticMarkerTransmitter(type("ManifestManager", (), {})())
    logical = [transmitter.build_run_frame(diagnostic_run_id, "RUN_START")]
    rates = (72, 80, 90, 120, 72, 80, 90, 120)
    for sequence_index, rate_hz in enumerate(rates):
        logical.append(
            transmitter.build_condition_frame(
                run_id=diagnostic_run_id,
                sequence_index=sequence_index,
                rate_hz=rate_hz,
                permutation_index=sequence_index // 4,
                position_in_permutation=sequence_index % 4,
            )
        )
    logical.append(transmitter.build_run_frame(diagnostic_run_id, "RUN_END"))
    attempt_count = DEFAULT_SEMANTIC_FRAME_RETRY_POLICY.max_frame_attempts
    frame_attempts = [
        _frame_manifest(frame, attempt_number=attempt)
        for frame in logical
        for attempt in range(1, attempt_count + 1)
    ]
    phase_b_bytes = [
        value
        for item in frame_attempts
        for value in item["encoded_marker_bytes"]
    ]
    phase_a_bytes = list(SAFE_MARKER_ALPHABET + SAFE_MARKER_ALPHABET)
    planned = []
    ordinal = 0
    for value in phase_a_bytes:
        ordinal += 1
        planned.append({"ordinal": ordinal, "phase": "A", "marker_byte": value})
    for item in frame_attempts:
        for byte_ordinal, value in enumerate(item["encoded_marker_bytes"]):
            ordinal += 1
            planned.append({
                "ordinal": ordinal,
                "phase": "B",
                "semantic_event_id": item["semantic_event_id"],
                "frame_type": item["frame_type"],
                "attempt_number": item["attempt_number"],
                "byte_ordinal": byte_ordinal,
                "marker_byte": value,
            })
    manifest = {
        "schema_version": EXPECTED_MANIFEST_SCHEMA,
        "validation_id": validation_id,
        "source_git_commit": source_git_commit,
        "firmware_identity": dict(firmware_identity),
        "board_identity": dict(board_identity),
        "runtime_identity": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
        },
        "test_policy_version": TEST_POLICY_VERSION,
        "oracle_policy_version": ORACLE_POLICY_VERSION,
        "marker_protocol_version": SEMANTIC_MARKER_PROTOCOL_VERSION,
        "marker_codec_identity": SEMANTIC_MARKER_CODEC_VERSION,
        "safe_marker_alphabet": list(SAFE_MARKER_ALPHABET),
        "diagnostic_run_id": diagnostic_run_id,
        "main_run_id": None,
        "main_slot_consumed": False,
        "sd_duration": SD_DURATION,
        "sd_command": SD_COMMAND,
        "expected_channel_count": policy.expected_channel_count,
        "expected_sample_rate_hz": policy.expected_sample_rate_hz,
        "expected_board_mode": policy.mode_during,
        "test_duration_s": policy.target_duration_s,
        "software_test_only": policy.software_test_only,
        "sample_rate_tolerance_fraction": policy.sample_rate_tolerance_fraction,
        "phase_a": {
            "marker_bytes": phase_a_bytes,
            "each_allowed_byte_minimum_count": 2,
            "quiet_min_rows": int(policy.phase_separation_s * policy.expected_sample_rate_hz * 0.8),
        },
        "phase_b": {
            "logical_events": [_frame_manifest(frame, attempt_number=1) for frame in logical],
            "frame_attempts": frame_attempts,
            "encoded_marker_bytes": phase_b_bytes,
            "formal_condition_rates_hz": list(rates),
            "event_cadence_s": policy.semantic_event_cadence_s,
        },
        "planned_host_send_sequence": planned,
        "expected_marker_count": len(planned),
        "created_at": _now(),
    }
    return manifest, tuple(logical)


def _event_projection(events) -> list[dict]:
    return [
        {
            "protocol_version": int(event.protocol_version),
            "frame_type": event.frame_type.name,
            "frame_type_code": int(event.frame_type),
            "semantic_event_id": int(event.semantic_event_id),
            "payload_hex": event.logical_payload.hex(),
            "transmission_attempt": int(event.transmission_attempt),
            "sd_sample_index": event.sd_sample_index,
            "wireless_packet_index": event.wireless_packet_index,
            "host_observation_time": event.host_observation_time,
        }
        for event in events
    ]


def _identity_projection(events: list[dict]) -> list[tuple]:
    seen = set()
    result = []
    for event in events:
        key = (
            event["protocol_version"],
            event["frame_type_code"],
            event["semantic_event_id"],
            event["payload_hex"],
        )
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result


def _alignment_summary(alignment: dict) -> dict:
    residuals = [abs(float(value)) for value in alignment.get("residuals_seconds") or ()]
    ordered = sorted(residuals)
    p95 = ordered[min(len(ordered) - 1, max(0, int(len(ordered) * 0.95 + 0.999) - 1))] if ordered else None
    primary = alignment.get("primary_fit") or {}
    return {
        **alignment,
        "anchor_count": alignment.get("matched_event_count"),
        "covered_time_span_s": (
            max(primary.get("host_observation_times") or [0])
            - min(primary.get("host_observation_times") or [0])
            if primary.get("host_observation_times")
            else None
        ),
        "fitted_effective_sd_sps": alignment.get("effective_sd_samples_per_host_second"),
        "drift_ppm": alignment.get("estimated_clock_drift_ppm"),
        "residual_rms_s": (
            (sum(value * value for value in residuals) / len(residuals)) ** 0.5
            if residuals else None
        ),
        "residual_p95_abs_s": p95,
        "final_sync_threshold_approval": "FINAL_SYNC_THRESHOLD_APPROVAL_PENDING",
    }


class CytonSDProductionContractService:
    """Backend authority for one independent real-hardware validation workflow."""

    def __init__(
        self,
        root: str | Path,
        *,
        board_manager=None,
        stream_service=None,
        repository_root: str | Path = ".",
        policy: ContractRunPolicy | None = None,
        backend_boot_identity: BackendBootIdentity | Mapping | None = None,
        repository_identity_provider: Callable[
            [Path], RepositorySourceIdentity | Mapping
        ] = read_repository_source_identity,
        notifier=None,
    ) -> None:
        self.root = Path(root)
        self.repository_root = Path(repository_root).resolve()
        self.board_manager = board_manager
        self.stream_service = stream_service
        self.policy = policy or ContractRunPolicy()
        self.repository_identity_provider = repository_identity_provider
        self.notifier = notifier
        self.backend_boot_identity = (
            normalize_backend_boot_identity(backend_boot_identity)
            if backend_boot_identity is not None
            else capture_backend_boot_identity(
                self.repository_root,
                repository_identity_provider=self.repository_identity_provider,
            )
        )
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._wireless: list[dict] = []
        self._logical_frames: tuple = ()
        self._restart_recovered = False
        self._history = self._load_json(self.root / "history.json", [])
        self._state = self._load_json(self.root / "current.json", self.initial_status())
        if self._state.get("status") in UNFINISHED_STATES:
            self._restart_recovered = True
        if self._state.get("status") == "AWAITING_SD_UPLOAD":
            capture = self._load_json(
                self.root / "runs" / str(self._state.get("validation_id")) / "hardware_capture.v1.json",
                {},
            )
            self._wireless = list(capture.get("wireless_marker_observations") or ())
        if self._restart_recovered:
            self._notify(
                "restart_recovery", "warning",
                "Cyton SD diagnostic state was recovered after backend restart; operator review is required",
            )

    @staticmethod
    def initial_status() -> dict:
        return {
            "schema_version": STATUS_SCHEMA,
            "status": "NOT_RUN",
            "classification": None,
            "validation_id": None,
            "phase": None,
            "elapsed_s": 0.0,
            "marker_bytes_sent": 0,
            "wireless_markers_observed": 0,
            "wireless_capture_status": "not_started",
            "safe_close_status": "not_started",
            "close_evidence": {
                "close_command_sent": False,
                "close_delay_completed": False,
                "board_acknowledged_close": False,
                "uploaded_sd_verified": False,
            },
            "expected_obci_filename": None,
            "failure_reasons": [],
            "real_hardware_required": True,
            "cyton_daisy_required": True,
            "microsd_required": True,
            "quest_required": False,
            "technical_validation_only": True,
            "scientific_authority": False,
            "main_slot_consumed": False,
            "auto_promotes_hardware_authority": False,
            "auto_promotes_methodology": False,
        }

    @staticmethod
    def _load_json(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    def _persist(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.root / "current.json", self._state, canonical=True)

    def status(self) -> dict:
        value = json.loads(json.dumps(self._state))
        value["runtime_source_identity"] = self._runtime_source_identity()
        if value.get("status") in {"RUNNING", "SAFE_STOPPING"} and value.get("hardware_started_monotonic_s") is not None:
            value["elapsed_s"] = max(0.0, time.monotonic() - float(value["hardware_started_monotonic_s"]))
        value["history"] = json.loads(json.dumps(self._history))
        if self._restart_recovered and value.get("status") in UNFINISHED_STATES:
            value["restart_recovered"] = True
            if value.get("status") in ACTIVE_STATES and self._task is None:
                value["runtime_attached"] = False
                value["recovery_notice"] = (
                    "The backend restarted during this validation. Preserve the evidence and stop "
                    "the interrupted workflow before starting another validation."
                )
            else:
                value["runtime_attached"] = True
        return value

    def _runtime_source_identity(self, *, checked_at_utc: str | None = None) -> dict:
        current = normalize_repository_source_identity(
            self.repository_identity_provider(self.repository_root)
        )
        return evaluate_hardware_source_identity(
            self.backend_boot_identity,
            current,
            checked_at_utc=checked_at_utc,
        )

    def _transition(self, status: str, **updates) -> None:
        previous = str(self._state.get("status") or "NOT_RUN")
        self._state.update({"status": status, **updates, "updated_at": _now()})
        self._persist()
        if status != previous and status in {"AWAITING_SD_UPLOAD", "ABORTED", "FAIL", "ERROR"}:
            severity = "info" if status == "AWAITING_SD_UPLOAD" else "warning" if status == "ABORTED" else "error"
            message = {
                "AWAITING_SD_UPLOAD": "Cyton SD diagnostic hardware recording complete; original SD file is required before a terminal result",
                "ABORTED": "Cyton SD diagnostic aborted after safe local cleanup",
                "FAIL": "Cyton SD diagnostic failed; review saved local diagnostic evidence",
                "ERROR": "Cyton SD diagnostic ended with an internal error; review saved local diagnostic evidence",
            }[status]
            self._notify(f"status_{status.lower()}", severity, message)

    def _notify(self, event: str, severity: str, message: str) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.notify(NotificationEvent(
                source="diagnostic",
                event=event,
                severity=severity,
                message=message,
                context={
                    "diagnostic": "cyton_sd_production_contract",
                    "validation_id": self._state.get("validation_id"),
                    "status": self._state.get("status"),
                    "classification": self._state.get("classification"),
                },
            ))
        except Exception:
            # Notification delivery is never diagnostic control authority.
            pass

    def _run_root(self) -> Path:
        identity = str(self._state.get("validation_id") or "")
        if not identity:
            raise RuntimeError("validation identity is unavailable")
        return self.root / "runs" / identity

    def _finish_history(self) -> None:
        identity = self._state.get("validation_id")
        if identity:
            summary = {
                "validation_id": identity,
                "status": self._state.get("status"),
                "classification": self._state.get("classification"),
                "started_at": self._state.get("started_at"),
                "completed_at": self._state.get("completed_at"),
                "firmware_identity": self._state.get("firmware_identity"),
                "backend_boot_commit": (
                    self._state.get("software_identity") or {}
                ).get("backend_boot_commit"),
                "repository_current_commit": (
                    self._state.get("software_identity") or {}
                ).get("repository_current_commit"),
                "raw_file_sha256": self._state.get("raw_file_sha256"),
                "result_path": self._state.get("result_path"),
            }
            self._history = [item for item in self._history if item.get("validation_id") != identity]
            self._history.insert(0, summary)
            atomic_write_json(self.root / "history.json", self._history, canonical=True)
        self._persist()

    def _record_preflight_failure(
        self,
        classification: str,
        reason: str,
        *,
        board_identity: Mapping | None = None,
        firmware_identity: Mapping | None = None,
        software_identity: Mapping | None = None,
    ) -> None:
        validation_id = datetime.now(timezone.utc).strftime("cyton-sd-%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
        software = dict(software_identity or self._runtime_source_identity())
        result = {
            "schema_version": RESULT_SCHEMA,
            "validation_id": validation_id,
            "status": "FAIL",
            "classification": classification,
            "start_timestamp": _now(),
            "end_timestamp": _now(),
            "application_git_commit": software.get("backend_boot_commit"),
            "software": software,
            "board_identity": dict(board_identity or {}),
            "firmware_identity": dict(firmware_identity or {}),
            "daisy_confirmation": bool(
                (board_identity or {}).get("daisy_attached")
                or str((board_identity or {}).get("board_family") or "").replace(" ", "") == "Cyton+Daisy"
            ),
            "sd_command": SD_COMMAND,
            "expected_manifest_sha256": None,
            "result_authority": EVIDENCE_AUTHORITY,
            "scientific_authority": False,
            "main_slot_consumed": False,
            "auto_promotes_hardware_authority": False,
            "auto_promotes_methodology": False,
            "failure_reasons": [{"code": classification, "detail": reason}],
            "hardware_evidence_class": "real_hardware_preflight_failure",
        }
        self._state = {
            **self.initial_status(),
            "status": "FAIL",
            "classification": classification,
            "validation_id": validation_id,
            "started_at": result["start_timestamp"],
            "completed_at": result["end_timestamp"],
            "board_identity": dict(board_identity or {}),
            "firmware_identity": dict(firmware_identity or {}),
            "failure_reasons": result["failure_reasons"],
            "software_identity": software,
            "result": result,
        }
        self._finish_history()
        self._notify("preflight_fail", "error", "Cyton SD diagnostic preflight failed; no diagnostic run was started")

    async def start(self, confirmations: Mapping[str, bool]) -> dict:
        if self._state.get("status") in UNFINISHED_STATES:
            raise RuntimeError("a Cyton SD production-contract validation is already active")
        manager = self.board_manager
        if manager is None or manager.board is None or manager.source_mode != "hardware" or manager.is_emulator:
            raise RuntimeError("REAL HARDWARE REQUIRED: select the real Cyton+Daisy backend")
        required = ("daisy_attached", "microsd_inserted", "safe_supply", "dongle_connected")
        missing = [name for name in required if confirmations.get(name) is not True]
        if missing:
            raise RuntimeError("operator preflight confirmations are incomplete: " + ", ".join(missing))
        if getattr(manager, "_impedance_running", False):
            raise RuntimeError("hardware validation is blocked during an impedance transaction")
        if getattr(manager, "recovery_required", False):
            raise RuntimeError("board configuration recovery is required before validation")
        validation_timestamp = _now()
        software_identity = self._runtime_source_identity(
            checked_at_utc=validation_timestamp
        )
        if not software_identity["hardware_validation_source_ready"]:
            reason = (
                "backend source identity is unsafe for real hardware validation: "
                f"boot={software_identity['backend_boot_commit']} "
                f"current={software_identity['repository_current_commit']} "
                f"boot_clean={software_identity['backend_boot_tracked_worktree_clean']} "
                f"current_clean={software_identity['repository_current_tracked_worktree_clean']}. "
                f"{software_identity['remediation']}"
            )
            self._record_preflight_failure(
                STALE_SOURCE_CLASSIFICATION,
                reason,
                software_identity=software_identity,
            )
            raise RuntimeError(f"{STALE_SOURCE_CLASSIFICATION}: {reason}")
        identity = manager.hardware_identity()
        daisy_present = (
            bool(identity.get("daisy_attached"))
            if identity.get("daisy_attached") is not None
            else str(identity.get("board_family") or "").replace(" ", "") == "Cyton+Daisy"
        )
        channel_count = int(identity.get("configured_channel_count") or identity.get("channel_count") or 0)
        if not daisy_present or channel_count != 16:
            self._record_preflight_failure(
                "FAIL_DAISY", "real 16-channel Cyton+Daisy state is required",
                board_identity=identity, firmware_identity=manager.firmware_identity,
                software_identity=software_identity,
            )
            raise RuntimeError("FAIL_DAISY: real 16-channel Cyton+Daisy state is required")
        firmware = dict(manager.firmware_identity)
        if firmware.get("status") != "established" or not firmware.get("identity"):
            self._record_preflight_failure(
                "FAIL_FIRMWARE_CAPABILITY", "firmware identity is unavailable",
                board_identity=identity, firmware_identity=firmware,
                software_identity=software_identity,
            )
            raise RuntimeError("FAIL_FIRMWARE_CAPABILITY: firmware identity is unavailable")
        if firmware["identity"] in set(self.policy.known_ineligible_firmware_versions):
            reason = (
                f"installed firmware {firmware['identity']} is explicitly ineligible under "
                f"{TEST_POLICY_VERSION}; no update was attempted"
            )
            self._record_preflight_failure(
                "FAIL_FIRMWARE_CAPABILITY", reason,
                board_identity=identity, firmware_identity=firmware,
                software_identity=software_identity,
            )
            raise RuntimeError("FAIL_FIRMWARE_CAPABILITY: " + reason)
        validation_id = datetime.now(timezone.utc).strftime("cyton-sd-%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
        diagnostic_run_id = "QC-CYTON-SD-" + validation_id.rsplit("-", 1)[-1]
        manifest, frames = build_expected_transmission_manifest(
            validation_id=validation_id,
            diagnostic_run_id=diagnostic_run_id,
            firmware_identity=firmware,
            board_identity=identity,
            source_git_commit=software_identity["backend_boot_commit"],
            policy=self.policy,
        )
        run_root = self.root / "runs" / validation_id
        run_root.mkdir(parents=True, exist_ok=False)
        manifest_path = run_root / "expected_transmission.v1.json"
        atomic_write_json(manifest_path, manifest, canonical=True)
        manifest_digest = canonical_json_sha256(manifest)
        self._logical_frames = frames
        self._wireless = []
        self._stop_event.clear()
        self._state = {
            **self.initial_status(),
            "status": "PREFLIGHT",
            "validation_id": validation_id,
            "diagnostic_run_id": diagnostic_run_id,
            "started_at": _now(),
            "source_git_commit": manifest["source_git_commit"],
            "software_identity": software_identity,
            "firmware_identity": firmware,
            "board_identity": identity,
            "daisy_confirmed": True,
            "sd_command": SD_COMMAND,
            "sd_duration": SD_DURATION,
            "board_mode": self.policy.mode_before,
            "test_policy_version": TEST_POLICY_VERSION,
            "expected_manifest_sha256": manifest_digest,
            "expected_marker_count": manifest["expected_marker_count"],
            "test_duration_s": self.policy.target_duration_s,
            "software_test_only": self.policy.software_test_only,
            "operator_confirmations": dict(confirmations),
        }
        self._persist()
        self._notify("started", "info", "Cyton SD diagnostic started; local backend lifecycle state is authoritative")
        self._task = asyncio.create_task(self._run_hardware(), name=f"cyton-sd-contract-{validation_id}")
        return self.status()

    def observe_wireless(self, observation) -> None:
        if self._state.get("status") not in {"RUNNING", "SAFE_STOPPING"}:
            return
        value = asdict(observation) if hasattr(observation, "__dataclass_fields__") else dict(observation)
        self._wireless.append(value)
        self._state["wireless_markers_observed"] = len(self._wireless)

    async def _interruptible_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                raise ContractAborted("operator requested safe stop")
            await asyncio.sleep(min(0.25, deadline - time.monotonic()))

    @staticmethod
    async def _pause_physical_stream(manager) -> bool:
        was_streaming = bool(getattr(manager, "_physical_streaming", False))
        if was_streaming:
            await asyncio.to_thread(manager.board.stop_stream)
            manager._physical_streaming = False
            await asyncio.sleep(0.1)
            await asyncio.to_thread(manager.board.get_board_data)
        return was_streaming

    @staticmethod
    async def _resume_physical_stream(manager, should_resume: bool) -> None:
        if should_resume and not bool(getattr(manager, "_physical_streaming", False)):
            await asyncio.to_thread(manager.board.start_stream, 45000)
            manager._physical_streaming = True

    async def _run_hardware(self) -> None:
        manager = self.board_manager
        sd_open = False
        safe_closed = False
        actual_writes: list[dict] = []
        semantic_evidence: list[dict] = []
        mode_response = None
        marker_mode_response = None
        marker_transport_evidence = None
        sd_response = None
        sd_response_evidence = None
        prior_physical_streaming = False
        acquired_at = time.monotonic()
        try:
            async with manager._impedance_lock:
                async with manager._lock:
                    if manager.source_mode != "hardware" or manager.board is None or manager.is_emulator:
                        raise RuntimeError("real hardware disconnected before preflight completed")
                    self._state["phase"] = "establishing_marker_mode"
                    prior_physical_streaming = await self._pause_physical_stream(manager)
                    try:
                        marker_transport_evidence = await asyncio.to_thread(
                            manager.establish_stopped_marker_mode,
                            provenance="cyton_sd_contract_marker_mode",
                        )
                    except CytonStoppedCommandError as marker_exc:
                        marker_transport_evidence = marker_exc.evidence
                        self._state["command_response_failure_classification"] = (
                            marker_exc.classification
                        )
                        self._state["marker_mode_transport_evidence"] = marker_transport_evidence
                        raise
                    pre_query = marker_transport_evidence["pre_set_mode_query"]
                    mode_response = pre_query["response"].get("parsed_ascii_frame")
                    self._state["preflight_board_mode_response"] = mode_response
                    marker_mode_response = marker_transport_evidence[
                        "marker_set_response"
                    ].get("parsed_ascii_frame")
                    self._state["marker_mode_transport_evidence"] = marker_transport_evidence
                    if marker_transport_evidence["transport_contamination_observed"]:
                        self._state["command_response_transport_status"] = (
                            "CONTAMINATED_BUT_FRAMED"
                        )
                    elif not marker_transport_evidence["set_acknowledgement_observed"]:
                        self._state["command_response_transport_status"] = (
                            "SET_RESPONSE_UNFRAMED_STATE_VERIFIED"
                        )
                    else:
                        self._state["command_response_transport_status"] = "CLEAN_FRAMED"
                    manager._semantic_marker_mode_generation = manager.connection_generation
                    manager.semantic_marker_transport_status = "physical_raw_aux_active"
                    self._state["phase"] = "opening_production_sd"
                    # Invocation is the side-effect boundary: from this point a
                    # missing/malformed response cannot prove that no file opened.
                    sd_open = True
                    sd_response_evidence = await asyncio.to_thread(
                        manager.send_stopped_cyton_command,
                        SD_COMMAND,
                        response_kind="sd_open",
                        provenance="cyton_sd_contract_production_sd_start",
                    )
                    sd_response = sd_response_evidence.get("parsed_ascii_frame")
                    self._state["sd_open_response_evidence"] = sd_response_evidence
                    if not response_is_framed(sd_response_evidence):
                        raise RuntimeError("Cyton did not confirm an SD filename after the open command")
                    self._state["expected_obci_filename"] = sd_response_evidence[
                        "obci_filename"
                    ]
                    await self._resume_physical_stream(manager, prior_physical_streaming)
                    if self.stream_service is not None:
                        self.stream_service.set_diagnostic_marker_callback(self.observe_wireless)
                    started_mono = time.monotonic()
                    self._transition(
                        "RUNNING",
                        phase="leading_quiet",
                        board_mode=self.policy.mode_during,
                        hardware_started_monotonic_s=started_mono,
                        wireless_capture_status="capturing_physical_raw_aux",
                    )
                    await self._interruptible_sleep(self.policy.leading_quiet_s)

                    self._state["phase"] = "marker_alphabet_sweep"
                    for ordinal, marker_byte in enumerate(
                        SAFE_MARKER_ALPHABET + SAFE_MARKER_ALPHABET,
                        start=1,
                    ):
                        if self._stop_event.is_set():
                            raise ContractAborted("operator requested safe stop")
                        wall = time.time()
                        mono = time.monotonic()
                        response = await asyncio.to_thread(
                            manager.send_board_command,
                            CYTON_MARKER_COMMAND_PREFIX + chr(marker_byte),
                            provenance="cyton_sd_contract_phase_a_marker_byte",
                        )
                        actual_writes.append({
                            "phase": "A", "ordinal": ordinal, "marker_byte": marker_byte,
                            "host_send_wall_time_s": wall, "host_send_monotonic_time_s": mono,
                            "board_response": response,
                        })
                        self._state["marker_bytes_sent"] = len(actual_writes)
                        await self._interruptible_sleep(DEFAULT_SEMANTIC_TRANSMISSION_TIMING.inter_byte_interval_s)

                    self._state["phase"] = "quiet_between_marker_phases"
                    await self._interruptible_sleep(self.policy.phase_separation_s)
                    self._state["phase"] = "experiment1_semantic_frames"
                    transmitter = SemanticMarkerTransmitter(manager)
                    semantic_start = time.monotonic()
                    for index, frame in enumerate(self._logical_frames):
                        if index:
                            target = semantic_start + index * self.policy.semantic_event_cadence_s
                            await self._interruptible_sleep(max(0.0, target - time.monotonic()))
                        evidence = await asyncio.to_thread(
                            transmitter.transmit_frame,
                            frame,
                            run_id=self._state["diagnostic_run_id"],
                            sequence_index=(index - 1 if frame.frame_type is FrameType.CONDITION_ONSET else None),
                        )
                        semantic_evidence.append(evidence)
                        for attempt in evidence["attempts"]:
                            for write in attempt.get("marker_writes") or ():
                                actual_writes.append({"phase": "B", **write, "semantic_event_id": evidence["semantic_event_id_uint32"]})
                        self._state["marker_bytes_sent"] = len(actual_writes)
                        self._state["elapsed_s"] = time.monotonic() - started_mono
                        self._persist()

                    self._state["phase"] = "sustained_streaming"
                    await self._interruptible_sleep(
                        max(0.0, self.policy.target_duration_s - (time.monotonic() - started_mono))
                    )
                    self._transition("SAFE_STOPPING", phase="production_safe_close")
                    close_stream_was_running = await self._pause_physical_stream(manager)
                    close_response_evidence = await asyncio.to_thread(
                        manager.send_stopped_cyton_command,
                        "j",
                        response_kind="sd_close",
                        provenance="cyton_sd_contract_production_sd_stop",
                    )
                    close_response = close_response_evidence.get("parsed_ascii_frame")
                    if not response_is_framed(close_response_evidence):
                        raise RuntimeError("Cyton SD close acknowledgement is missing or invalid")
                    sd_open = False
                    await asyncio.sleep(self.policy.close_delay_s)
                    safe_closed = True
                    restore_response_evidence = await asyncio.to_thread(
                        manager.send_stopped_cyton_command,
                        "/0",
                        response_kind="default_set",
                        provenance="cyton_sd_contract_restore_default_mode",
                    )
                    if not response_is_framed(restore_response_evidence):
                        raise RuntimeError("Cyton /0 restoration acknowledgement is missing or invalid")
                    await self._resume_physical_stream(manager, close_stream_was_running)
                    manager._semantic_marker_mode_generation = None
                    manager.semantic_marker_transport_status = "inactive"
                    ended_mono = time.monotonic()
                    evidence = {
                        "schema_version": "cyton_sd_production_contract_hardware_capture.v1",
                        "validation_id": self._state["validation_id"],
                        "mode_query_response": mode_response,
                        "marker_mode_response": marker_mode_response,
                        "marker_mode_transport_evidence": marker_transport_evidence,
                        "sd_open_response": sd_response,
                        "sd_open_response_evidence": sd_response_evidence,
                        "sd_close_response": close_response,
                        "sd_close_response_evidence": close_response_evidence,
                        "restore_mode_response_evidence": restore_response_evidence,
                        "close_evidence": {
                            "close_command_sent": True,
                            "close_delay_completed": True,
                            "board_acknowledged_close": True,
                            "uploaded_sd_verified": False,
                        },
                        "hardware_started_monotonic_s": started_mono,
                        "hardware_ended_monotonic_s": ended_mono,
                        "hardware_elapsed_s": ended_mono - started_mono,
                        "marker_writes": actual_writes,
                        "semantic_transmission_evidence": semantic_evidence,
                        "wireless_marker_observations": self._wireless,
                    }
                    atomic_write_json(self._run_root() / "hardware_capture.v1.json", evidence, canonical=True)
                    self._transition(
                        "AWAITING_SD_UPLOAD",
                        phase="awaiting_original_board_file",
                        elapsed_s=ended_mono - started_mono,
                        hardware_completed_at=_now(),
                        safe_close_status="command_sent_and_delay_completed",
                        close_evidence={
                            "close_command_sent": True,
                            "close_delay_completed": True,
                            "board_acknowledged_close": True,
                            "uploaded_sd_verified": False,
                        },
                        board_mode="default_/0_restored",
                        wireless_markers_observed=len(self._wireless),
                        wireless_capture_status=(
                            "observations_captured" if self._wireless else "no_observations_captured"
                        ),
                        upload_instructions=[
                            "Power down and handle the board safely.",
                            "Remove the microSD card.",
                            "Copy the indicated OBCI_XX.TXT file unchanged.",
                            "Upload that exact original board file; do not convert it in the GUI.",
                        ],
                    )
        except ContractAborted as exc:
            close_evidence = await self._cleanup_after_interruption(sd_open=sd_open)
            self._write_partial_capture(
                mode_response=mode_response,
                marker_mode_response=marker_mode_response,
                sd_response=sd_response,
                marker_writes=actual_writes,
                semantic_evidence=semantic_evidence,
                close_evidence=close_evidence,
            )
            self._transition(
                "ABORTED", classification="ABORTED", phase="aborted",
                completed_at=_now(), failure_reasons=[str(exc)],
                safe_close_status=(
                    "command_sent_and_delay_completed"
                    if close_evidence["close_command_sent"] and close_evidence["close_delay_completed"]
                    else "close_not_confirmed"
                ),
                close_evidence=close_evidence,
            )
            self._finish_history()
        except Exception as exc:
            close_evidence = await self._cleanup_after_interruption(sd_open=sd_open)
            self._write_partial_capture(
                mode_response=mode_response,
                marker_mode_response=marker_mode_response,
                sd_response=sd_response,
                marker_writes=actual_writes,
                semantic_evidence=semantic_evidence,
                close_evidence=close_evidence,
            )
            if self._state.get("phase") == "opening_production_sd":
                classification = "FAIL_SD_FILE_OPEN"
            elif self._state.get("phase") == "establishing_marker_mode":
                classification = {
                    "MARKER_MODE_NOT_VERIFIED": "FAIL_MARKER_MODE_NOT_VERIFIED",
                    "COMMAND_RESPONSE_TRANSPORT_FAILURE": "FAIL_COMMAND_RESPONSE_TRANSPORT",
                    "NATIVE_BRAINFLOW_ERROR": "FAIL_NATIVE_BRAINFLOW_COMMAND",
                }.get(
                    self._state.get("command_response_failure_classification"),
                    "FAIL_MARKER_MODE_NOT_ESTABLISHED",
                )
            else:
                classification = "ERROR"
            self._transition(
                "FAIL" if classification != "ERROR" else "ERROR",
                classification=classification, phase="error", completed_at=_now(),
                failure_reasons=[f"{type(exc).__name__}: {exc}"],
                safe_close_status=(
                    "command_sent_and_delay_completed"
                    if close_evidence["close_command_sent"] and close_evidence["close_delay_completed"]
                    else ("command_sent_and_delay_completed" if safe_closed else "close_not_confirmed")
                ),
                close_evidence=close_evidence,
            )
            self._finish_history()
        finally:
            try:
                await self._resume_physical_stream(
                    manager,
                    prior_physical_streaming and bool(getattr(manager, "is_streaming", False)),
                )
            except Exception as exc:
                manager.recovery_required = True
                manager.recovery_reason = f"Cyton SD diagnostic could not restore streaming: {exc}"
            if self.stream_service is not None:
                self.stream_service.set_diagnostic_marker_callback(None)
            self._state["exclusive_hardware_lock_elapsed_s"] = time.monotonic() - acquired_at
            self._persist()

    def _write_partial_capture(
        self,
        *,
        mode_response,
        marker_mode_response,
        sd_response,
        marker_writes: list[dict],
        semantic_evidence: list[dict],
        close_evidence: Mapping,
    ) -> None:
        if not self._state.get("validation_id"):
            return
        evidence = {
            "schema_version": "cyton_sd_production_contract_hardware_capture.v1",
            "validation_id": self._state["validation_id"],
            "partial_capture": True,
            "mode_query_response": mode_response,
            "marker_mode_response": marker_mode_response,
            "marker_mode_transport_evidence": self._state.get(
                "marker_mode_transport_evidence"
            ),
            "sd_open_response": sd_response,
            "sd_open_response_evidence": self._state.get("sd_open_response_evidence"),
            "marker_writes": list(marker_writes),
            "semantic_transmission_evidence": list(semantic_evidence),
            "wireless_marker_observations": list(self._wireless),
            "close_evidence": dict(close_evidence),
        }
        atomic_write_json(self._run_root() / "hardware_capture.v1.json", evidence, canonical=True)

    async def _cleanup_after_interruption(self, *, sd_open: bool) -> dict:
        close_evidence = {
            "close_command_sent": False,
            "close_delay_completed": False,
            "board_acknowledged_close": False,
            "uploaded_sd_verified": False,
        }
        manager = self.board_manager
        if manager is None or manager.board is None:
            return close_evidence
        stream_was_running = False
        try:
            stream_was_running = await self._pause_physical_stream(manager)
            if sd_open:
                close_evidence["close_command_sent"] = True
                response_evidence = None
                try:
                    response_evidence = await asyncio.to_thread(
                        manager.send_stopped_cyton_command,
                        "j",
                        response_kind="sd_close",
                        provenance="cyton_sd_contract_cleanup_sd_stop",
                    )
                    close_evidence["close_response_evidence"] = response_evidence
                    close_evidence["board_acknowledged_close"] = response_is_framed(
                        response_evidence
                    )
                finally:
                    await asyncio.sleep(self.policy.close_delay_s)
                    close_evidence["close_delay_completed"] = True
                if not response_is_framed(response_evidence or {}):
                    raise RuntimeError("Cyton SD cleanup close acknowledgement is unknown")
            restore_evidence = await asyncio.to_thread(
                manager.send_stopped_cyton_command,
                "/0",
                response_kind="default_set",
                provenance="cyton_sd_contract_cleanup_restore_mode",
            )
            close_evidence["restore_mode_response_evidence"] = restore_evidence
            if not response_is_framed(restore_evidence):
                raise RuntimeError("Cyton cleanup /0 acknowledgement is missing or invalid")
            manager._semantic_marker_mode_generation = None
            manager.semantic_marker_transport_status = "inactive"
        except Exception as exc:
            close_evidence["cleanup_error"] = f"{type(exc).__name__}: {exc}"
            manager.recovery_required = True
            manager.recovery_reason = "Cyton SD diagnostic cleanup could not prove a safe board state"
        finally:
            try:
                await self._resume_physical_stream(manager, stream_was_running)
            except Exception:
                manager.recovery_required = True
                manager.recovery_reason = "Cyton SD diagnostic cleanup could not restore streaming"
        return close_evidence

    async def stop(self) -> dict:
        status = self._state.get("status")
        if status in ACTIVE_STATES:
            if self._task is None:
                self._transition(
                    "ABORTED", classification="ABORTED", phase="aborted_after_backend_restart",
                    completed_at=_now(),
                    failure_reasons=["operator closed an interrupted validation after backend restart"],
                    safe_close_status="close_state_unknown_after_restart",
                )
                self._finish_history()
                return self.status()
            self._stop_event.set()
            if status not in {"VALIDATING_RAW_SD", "VALIDATING_PRODUCTION_PATH"}:
                self._state["phase"] = "operator_safe_stop_requested"
                self._persist()
            return self.status()
        if status == "AWAITING_SD_UPLOAD":
            self._transition(
                "ABORTED", classification="ABORTED", phase="aborted_while_awaiting_upload",
                completed_at=_now(), failure_reasons=["operator abandoned validation while awaiting the original SD file"],
                abort_reason="operator_abandoned_awaiting_original_sd_file",
            )
            self._finish_history()
        return self.status()

    def _source_digest_consumed(self, digest: str) -> bool:
        return any(item.get("raw_file_sha256") == digest for item in self._history)

    @staticmethod
    def _preservation_path(destination: Path, digest: str) -> Path:
        digest_token = digest.removeprefix("sha256:")[:12]
        base = destination.with_name(
            f"{destination.name}.incomplete-{digest_token}.preserved"
        )
        if not base.exists():
            return base
        return destination.with_name(
            f"{destination.name}.incomplete-{digest_token}-{uuid.uuid4().hex[:8]}.preserved"
        )

    @classmethod
    def _install_original_source(
        cls, destination: Path, source: bytes, digest: str
    ) -> dict:
        """Install verified bytes without overwriting interrupted evidence."""

        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and _sha256(destination.read_bytes()) == digest:
            return {
                "status": "reused_verified_existing_original",
                "preserved_interrupted_filename": None,
            }

        staging = destination.with_name(
            f".{destination.name}.upload-{uuid.uuid4().hex[:12]}.tmp"
        )
        preserved: Path | None = None
        try:
            with staging.open("xb") as handle:
                handle.write(source)
                handle.flush()
                os.fsync(handle.fileno())
            if _sha256(staging.read_bytes()) != digest:
                raise IOError("staged original SD bytes failed digest verification")
            if destination.exists():
                existing_digest = _sha256(destination.read_bytes())
                preserved = cls._preservation_path(destination, existing_digest)
                destination.replace(preserved)
            try:
                staging.replace(destination)
            except Exception:
                if preserved is not None and preserved.exists() and not destination.exists():
                    preserved.replace(destination)
                    preserved = None
                raise
        except Exception:
            try:
                if staging.exists():
                    staging.unlink()
            except OSError:
                pass
            raise
        return {
            "status": (
                "installed_after_preserving_interrupted_copy"
                if preserved is not None
                else "installed_verified_original"
            ),
            "preserved_interrupted_filename": preserved.name if preserved is not None else None,
        }

    async def upload(self, filename: str, raw: bytes) -> dict:
        if self._state.get("status") != "AWAITING_SD_UPLOAD":
            raise RuntimeError("the workflow is not awaiting an SD upload")
        name = str(filename or "")
        if Path(name).name != name or "/" in name or "\\" in name or not OBCI_FILENAME.fullmatch(name):
            raise ValueError(
                f"upload filename {name!r} is not a Cyton OBCI_00.TXT–OBCI_FF.TXT board filename"
            )
        source = bytes(raw)
        if not source or len(source) > MAX_UPLOAD_BYTES:
            raise ValueError("uploaded SD source is empty or exceeds the 64-MiB diagnostic limit")
        digest = _sha256(source)
        if self._source_digest_consumed(digest):
            raise ValueError("this SD source digest was already consumed by another validation")
        destination = self._run_root() / "sd_original" / name
        upload_recovery = self._install_original_source(destination, source, digest)
        if _sha256(destination.read_bytes()) != digest:
            raise IOError("preserved original SD bytes failed digest verification")
        self._transition(
            "VALIDATING_RAW_SD", phase="independent_raw_oracle", uploaded_filename=name,
            raw_file_sha256=digest, original_byte_preservation_status="verified_exact_bytes",
            upload_recovery=upload_recovery,
            close_evidence={
                **dict(self._state.get("close_evidence") or {}),
                "uploaded_sd_verified": False,
            },
        )
        manifest = self._load_json(self._run_root() / "expected_transmission.v1.json", {})
        if canonical_json_sha256(manifest) != self._state.get("expected_manifest_sha256"):
            return self._finalize_failure(
                "ERROR",
                [{"code": "ERROR", "detail": "immutable expected-transmission manifest digest mismatch"}],
            )
        capture = self._load_json(self._run_root() / "hardware_capture.v1.json", {})
        oracle = await asyncio.to_thread(
            validate_raw_sd_bytes,
            source,
            manifest,
            original_filename=name,
            expected_filename=self._state.get("expected_obci_filename"),
            close_response_metadata=capture.get("sd_close_response"),
        )
        atomic_write_json(self._run_root() / "independent_raw_oracle.v1.json", oracle, canonical=True)
        if not oracle["passed"]:
            classification = (oracle["failure_reasons"] or [{"code": "FAIL_RAW_FORMAT"}])[0]["code"]
            return self._finalize_failure(classification, oracle["failure_reasons"], oracle=oracle)

        self._transition("VALIDATING_PRODUCTION_PATH", phase="production_parser_and_semantic_normalization")
        try:
            production_rows = await asyncio.to_thread(parse_openbci_cyton_daisy_sd, destination)
            production = normalize_openbci_sd_events(production_rows)
        except Exception as exc:
            return self._finalize_failure(
                "FAIL_PRODUCTION_PARSER_PARITY",
                [{
                    "code": "FAIL_PRODUCTION_PARSER_PARITY",
                    "detail": f"production ingest rejected oracle-passing bytes: {type(exc).__name__}: {exc}",
                }],
                oracle=oracle,
            )
        production_events = _event_projection(production.events)
        oracle_events = [
            {
                "protocol_version": frame["protocol_version"],
                "frame_type": frame["frame_type"],
                "frame_type_code": frame["frame_type_code"],
                "semantic_event_id": frame["semantic_event_id"],
                "payload_hex": frame["payload_hex"],
                "transmission_attempt": index,
                "sd_sample_index": frame["sd_sample_index"],
            }
            for frame in oracle["semantic_decode"]["frames"]
            for index in [1]
        ]
        production_marker_rows = [
            {"sd_sample_index": row.frame_index, "marker_byte": row.marker_byte}
            for row in production_rows if row.marker_byte not in {None, 0}
        ]
        semantic_projection = lambda item: (
            item["protocol_version"], item["frame_type_code"], item["semantic_event_id"],
            item["payload_hex"], item["sd_sample_index"],
        )
        parser_parity = {
            "row_count_equal": len(production_rows) == oracle["row_format"]["row_count"],
            "marker_observations_equal": production_marker_rows == oracle["nonzero_marker_observations"],
            "semantic_frames_equal": [semantic_projection(item) for item in production_events]
            == [semantic_projection(item) for item in oracle_events],
            "production_diagnostics": [
                item.to_dict() for item in production.diagnostics
                if not _is_expected_phase_a_run(item, manifest)
            ],
        }
        parser_parity["passed"] = all(
            parser_parity[key] for key in ("row_count_equal", "marker_observations_equal", "semantic_frames_equal")
        ) and not parser_parity["production_diagnostics"]
        if not parser_parity["passed"]:
            return self._finalize_failure(
                "FAIL_PRODUCTION_PARSER_PARITY",
                [{"code": "FAIL_PRODUCTION_PARSER_PARITY", "detail": "independent oracle and production ingest disagree"}],
                oracle=oracle, production_parser={"events": production_events, "parity": parser_parity},
            )

        wireless_observations = tuple(
            MarkerByteObservation(
                marker_byte=int(value["marker_byte"]),
                source_path=SourcePath.WIRELESS,
                source_position=int(value["wireless_packet_index"]),
                wireless_packet_index=int(value["wireless_packet_index"]),
                wireless_package_counter=int(value["wireless_packet_counter"]),
                host_observation_time=float(value["host_observation_timestamp_s"]),
                host_clock_domain=str(value.get("host_clock_domain") or "lsl_local_clock.v1"),
            )
            for value in self._wireless
        )
        wireless = normalize_marker_observations(wireless_observations)
        wireless_events = _event_projection(wireless.events)
        expected_unique = _identity_projection(
            [
                {
                    "protocol_version": value["protocol_version"],
                    "frame_type_code": value["frame_type_code"],
                    "semantic_event_id": value["semantic_event_id"],
                    "payload_hex": value["payload_hex"],
                }
                for value in manifest["phase_b"]["logical_events"]
            ]
        )
        sd_unique = _identity_projection(production_events)
        wireless_unique = _identity_projection(wireless_events)
        parity = {
            "expected_event_count": len(expected_unique),
            "wireless_recovered_count": len(wireless_unique),
            "sd_independent_recovered_count": oracle["semantic_decode"]["unique_event_count"],
            "sd_production_recovered_count": len(sd_unique),
            "missing_on_wireless": [list(value) for value in expected_unique if value not in wireless_unique],
            "missing_on_sd": [list(value) for value in expected_unique if value not in sd_unique],
            "unexpected_on_wireless": [list(value) for value in wireless_unique if value not in expected_unique],
            "unexpected_on_sd": [list(value) for value in sd_unique if value not in expected_unique],
            "wireless_decode_diagnostics": [
                value.to_dict() for value in wireless.diagnostics
                if not _is_expected_phase_a_run(value, manifest)
            ],
        }
        parity["passed"] = not any(
            parity[key] for key in (
                "missing_on_wireless", "missing_on_sd", "unexpected_on_wireless",
                "unexpected_on_sd", "wireless_decode_diagnostics",
            )
        )
        if not parity["passed"]:
            return self._finalize_failure(
                "FAIL_WIRELESS_SD_PARITY",
                [{"code": "FAIL_WIRELESS_SD_PARITY", "detail": "Wireless and SD semantic event identities differ"}],
                oracle=oracle, production_parser={"events": production_events, "parity": parser_parity},
                wireless_sd_parity=parity,
            )

        logical = manifest["phase_b"]["logical_events"]
        host_manifest = build_host_run_marker_manifest(
            manifest["diagnostic_run_id"],
            protocol_version=manifest["marker_protocol_version"],
            expected_event_ids=[value["semantic_event_id"] for value in logical],
            expected_frame_sequence=[FrameType(value["frame_type_code"]) for value in logical],
            expected_conditions=[
                (
                    value["semantic_event_id"],
                    ConditionIdentity(
                        condition_code=bytes.fromhex(value["payload_hex"])[0],
                        sequence_index=int.from_bytes(bytes.fromhex(value["payload_hex"])[1:3], "big"),
                        permutation_index=int.from_bytes(bytes.fromhex(value["payload_hex"])[3:5], "big"),
                        position_within_permutation=bytes.fromhex(value["payload_hex"])[5],
                    ),
                )
                for value in logical if value["frame_type_code"] == int(FrameType.CONDITION_ONSET)
            ],
        )
        try:
            alignment = align_normalized_events(
                tuple(production.events) + tuple(wireless.events),
                host_manifest,
                thresholds=AlignmentThresholds(),
                normalization_diagnostics=tuple(
                    value for value in tuple(production.diagnostics) + tuple(wireless.diagnostics)
                    if not _is_expected_phase_a_run(value, manifest)
                ),
            ).to_dict()
        except Exception as exc:
            return self._finalize_failure(
                "FAIL_ALIGNMENT_NOT_EVALUABLE",
                [{"code": "FAIL_ALIGNMENT_NOT_EVALUABLE", "detail": f"{type(exc).__name__}: {exc}"}],
                oracle=oracle, production_parser={"events": production_events, "parity": parser_parity},
                wireless_sd_parity=parity,
            )
        alignment = _alignment_summary(alignment)
        if not alignment.get("fit_available"):
            return self._finalize_failure(
                "FAIL_ALIGNMENT_NOT_EVALUABLE",
                [{"code": "FAIL_ALIGNMENT_NOT_EVALUABLE", "detail": "production affine map could not be constructed"}],
                oracle=oracle, production_parser={"events": production_events, "parity": parser_parity},
                wireless_sd_parity=parity, affine_alignment=alignment,
            )

        result = self._base_result("PASS", "PASS")
        result.update({
            "uploaded_filename": name,
            "raw_file_sha256": digest,
            "original_byte_preservation_status": "verified_exact_bytes",
            "row_format_result": oracle["row_format"],
            "channel_count_result": oracle["channel_count"],
            "aux_format_result": oracle["aux_format"],
            "counter_continuity_result": oracle["counter_continuity"],
            "effective_rate_result": oracle["effective_rate"],
            "write_overrun_result": oracle["sd_write_health"],
            "alphabet_sweep_result": oracle["alphabet_sweep"],
            "independent_semantic_decode_result": oracle["semantic_decode"],
            "production_parser_result": {"events": production_events, "parity": parser_parity},
            "independent_vs_production_parity": parser_parity,
            "wireless_vs_sd_event_parity": parity,
            "affine_alignment_result": alignment,
            "hardware_evidence_class": (
                "SOFTWARE_TEST_ONLY_NOT_REAL_HARDWARE_EVIDENCE"
                if self._state.get("software_test_only")
                else "real_hardware_uploaded_original_sd_verified"
            ),
            "structural_marker_contract": "PASS",
            "sync_threshold_status": "FINAL_SYNC_THRESHOLD_APPROVAL_PENDING",
            "failure_reasons": [],
        })
        return self._store_result(result)

    def _base_result(self, status: str, classification: str) -> dict:
        return {
            "schema_version": RESULT_SCHEMA,
            "validation_id": self._state.get("validation_id"),
            "status": status,
            "classification": classification,
            "start_timestamp": self._state.get("started_at"),
            "end_timestamp": _now(),
            "application_git_commit": self._state.get("source_git_commit"),
            "software": self._state.get("software_identity"),
            "board_identity": self._state.get("board_identity"),
            "firmware_identity": self._state.get("firmware_identity"),
            "daisy_confirmation": self._state.get("daisy_confirmed"),
            "sd_command": self._state.get("sd_command"),
            "board_mode": self._state.get("board_mode"),
            "expected_obci_filename": self._state.get("expected_obci_filename"),
            "expected_manifest_sha256": self._state.get("expected_manifest_sha256"),
            "result_authority": EVIDENCE_AUTHORITY,
            "scientific_authority": False,
            "main_slot_consumed": False,
            "auto_promotes_hardware_authority": False,
            "auto_promotes_methodology": False,
            "software_test_only": bool(self._state.get("software_test_only")),
        }

    def _finalize_failure(self, classification: str, reasons: list, **details) -> dict:
        result = self._base_result("FAIL", classification)
        result.update(details)
        result.update({
            "uploaded_filename": self._state.get("uploaded_filename"),
            "raw_file_sha256": self._state.get("raw_file_sha256"),
            "original_byte_preservation_status": self._state.get("original_byte_preservation_status"),
            "failure_reasons": reasons,
            "hardware_evidence_class": (
                "SOFTWARE_TEST_ONLY_NOT_REAL_HARDWARE_EVIDENCE"
                if self._state.get("software_test_only")
                else "real_hardware_contract_failure"
            ),
        })
        return self._store_result(result)

    def _store_result(self, result: dict) -> dict:
        path = self._run_root() / "cyton_sd_production_contract_validation.v1.json"
        atomic_write_json(path, result, canonical=True)
        oracle = result.get("oracle") or {}
        uploaded_sd_verified = bool(
            result.get("status") == "PASS" or oracle.get("passed") is True
        )
        self._state.update({
            "status": result["status"],
            "classification": result["classification"],
            "phase": "complete",
            "completed_at": result["end_timestamp"],
            "failure_reasons": list(result.get("failure_reasons") or ()),
            "result": result,
            "result_path": str(path),
            "close_evidence": {
                **dict(self._state.get("close_evidence") or {}),
                "uploaded_sd_verified": uploaded_sd_verified,
            },
        })
        self._finish_history()
        self._notify(
            "terminal_pass" if result["status"] == "PASS" else "terminal_fail",
            "info" if result["status"] == "PASS" else "error",
            f"Cyton SD diagnostic terminal result: {result['status']}",
        )
        return self.status()


__all__ = [
    "ACTIVE_STATES",
    "ContractRunPolicy",
    "CytonSDProductionContractService",
    "EVIDENCE_AUTHORITY",
    "MAX_UPLOAD_BYTES",
    "RESULT_SCHEMA",
    "SD_COMMAND",
    "SD_DURATION",
    "STATUS_SCHEMA",
    "TEST_POLICY_VERSION",
    "build_expected_transmission_manifest",
]
