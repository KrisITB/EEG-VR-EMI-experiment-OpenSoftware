"""Persisted, QC-only orchestration records for guided real-hardware checks."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256, sha256_bytes


PROFILES = {
    "technical_validation_cyton_daisy_timing.v1": {
        "run_slots": [1], "input_type": "dummy_load", "requires_daisy": True,
        "requires_sd": True,
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TechnicalWorkflowError(RuntimeError):
    pass


#: pm427/pm431: what ``result_authority`` takes from a timing evidence file (its canonical digest and
#: the two identity fields), per SHA-256 of the file's exact bytes. The pure-Python canonical hash of
#: about 3.6 MB ran on every Protocol content build. The same approach as ``eeg.study_config``'s parsed
#: cache: the file is still read on every call and the values are reused only for byte-for-byte the
#: same content (never a path/mtime/size key). A file that fails to parse or hash is never kept.
_EVIDENCE_DIGESTS: dict[str, tuple[str, dict[str, Any]]] = {}
_EVIDENCE_DIGESTS_LOCK = threading.Lock()
_EVIDENCE_DIGESTS_MAX = 16


def _timing_evidence(raw: bytes) -> Callable[[], tuple[str, Any]]:
    """Parse now (bytes that do not parse raise here); the returned call gives
    ``(canonical digest, identity fields)``, hashing only if these bytes are new."""

    key = sha256_bytes(raw)
    with _EVIDENCE_DIGESTS_LOCK:
        hit = _EVIDENCE_DIGESTS.get(key)
    if hit is not None:
        return lambda: hit
    evidence = json.loads(raw.decode("utf-8"))

    def digested() -> tuple[str, Any]:
        digest = canonical_json_sha256(evidence)
        if not isinstance(evidence, dict):
            return digest, evidence  # not a timing evidence document: never kept
        value = (digest, {name: evidence.get(name) for name in ("evidence_id", "evidence_origin")})
        with _EVIDENCE_DIGESTS_LOCK:
            if len(_EVIDENCE_DIGESTS) >= _EVIDENCE_DIGESTS_MAX:
                _EVIDENCE_DIGESTS.clear()
            _EVIDENCE_DIGESTS[key] = value
        return value

    return digested


class TechnicalValidationWorkflowService:
    """Persist workflow authority separately from the formal attempt ledger."""

    def __init__(self, root: str | Path, *, data_root: str | Path) -> None:
        self.root = Path(root).resolve(strict=False)
        self.data_root = Path(data_root).resolve(strict=False)
        if (
            self.root == self.data_root
            or self.root in self.data_root.parents
            or self.data_root in self.root.parents
        ):
            raise TechnicalWorkflowError("technical workflow state must be outside production data")
        self.root.mkdir(parents=True, exist_ok=True)
        self._mark_interrupted_after_restart()

    def _path(self, workflow_id: str) -> Path:
        token = str(workflow_id).strip().lower()
        if not token or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for character in token):
            raise TechnicalWorkflowError("invalid technical workflow identity")
        path = (self.root / token).resolve(strict=False)
        if self.root not in path.parents:
            raise TechnicalWorkflowError("technical workflow escapes its root")
        return path

    def _mark_interrupted_after_restart(self) -> None:
        for state in self.list():
            if state.get("status") in {"queued", "running"}:
                state.update(
                    status="interrupted",
                    active_step="Reconnect and review the recorded Run before continuing",
                    updated_at=_now(),
                )
                self.save(state["workflow_id"], state)

    def list(self) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        values = []
        for path in sorted(self.root.iterdir()):
            state_path = path / "workflow_state.v1.json"
            if not path.is_dir() or not state_path.is_file():
                continue
            try:
                values.append(json.loads(state_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                values.append({"workflow_id": path.name, "status": "unreadable"})
        return values

    def status(self, workflow_id: str) -> dict[str, Any]:
        try:
            return json.loads((self._path(workflow_id) / "workflow_state.v1.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TechnicalWorkflowError("technical workflow state is unavailable") from exc

    def save(self, workflow_id: str, state: Mapping[str, Any]) -> None:
        atomic_write_json(self._path(workflow_id) / "workflow_state.v1.json", dict(state), canonical=True)

    def latest(self, profile_id: str) -> dict[str, Any] | None:
        rows = [row for row in self.list() if row.get("workflow_profile") == profile_id]
        return sorted(rows, key=lambda row: str(row.get("created_at") or ""))[-1] if rows else None

    def result_authority(self, result_id: str) -> dict[str, Any]:
        """Revalidate the exact saved workflow result used by governance."""

        state = self.status(result_id)
        result = state.get("result") if isinstance(state.get("result"), Mapping) else {}
        profile = str(state.get("workflow_profile") or "")
        eligible = bool(
            state.get("status") == "complete"
            and result.get("selection_eligible") is True
            and result.get("evaluable") is True
            and result.get("passed") is True
            and result.get("status") == "passed"
        )
        reason = None
        if profile == "technical_validation_cyton_daisy_timing.v1":
            eligible = bool(
                state.get("status") == "complete"
                and result.get("status") == "candidate_review_required"
                and result.get("scientific_authority") is False
                and result.get("main_slot_effect") == "none"
                and result.get("correction_applied") is False
            )
            try:
                publication = state.get("publication") or {}
                # eeg-review E1: read the publication from THIS workflow's own folder, never from the
                # absolute path stored at publication time (a copied workflow -- Main test mode's seed --
                # would otherwise open the source store's file). The stored name must be the one the
                # result digest gives; the folder is the one publish_timing_result was given.
                expected_name = (
                    "cyton_daisy_timing_result_"
                    f"{str(publication['result_id']).replace(':', '-')[:23]}.v1.json"
                )
                if Path(str(publication["result_path"])).name != expected_name:
                    raise ValueError("stored timing publication name does not match its result")
                published_path = self._path(str(state["workflow_id"])) / "publications" / expected_name
                published = json.loads(published_path.read_text(encoding="utf-8"))
                reference = state.get("timing_evidence") or {}
                evidence_path = self._path(str(state["workflow_id"])) / str(reference["relative_path"])
                digested = _timing_evidence(evidence_path.read_bytes())
                if eligible and canonical_json_sha256(published) == canonical_json_sha256(result):
                    digest, evidence = digested()
                    eligible = bool(
                        digest == reference.get("digest")
                        and evidence.get("evidence_id") == reference.get("evidence_id")
                        and evidence.get("evidence_origin") == "server_owned_real_hardware"
                    )
                else:
                    eligible = False
            except (KeyError, OSError, json.JSONDecodeError, TypeError, ValueError):
                eligible = False
                reason = "saved timing result or server evidence failed exact re-verification"
        else:
            # P5: a saved result of a retired workflow profile (dry hardware,
            # phantom reversal pair) is history only and never eligible. P6:
            # so is a saved result of the retired refresh-settling workflow
            # (Workflow 5); Main's settling comes only from the signed
            # headset response check.
            eligible = False
            reason = "saved result belongs to a retired technical-validation workflow"
        return {
            "result_id": str(state.get("workflow_id") or result_id),
            "workflow_profile": profile,
            "eligible": eligible,
            "reason": reason or (None if eligible else "saved result is not evaluable and passed"),
            "result": dict(result),
            "publication": state.get("publication"),
        }

    def begin(
        self,
        profile_id: str,
        *,
        equipment: Mapping[str, Any],
        operator_confirmed: bool,
        input_confirmed: bool,
    ) -> dict[str, Any]:
        profile = PROFILES.get(profile_id)
        if profile is None:
            raise TechnicalWorkflowError("unknown guided technical-validation workflow")
        blockers = []
        if not operator_confirmed:
            blockers.append("Explicit operator confirmation is required")
        for required, key, label in (
            (True, "real_eeg", "Real Cyton is required"),
            (profile["requires_daisy"], "daisy", "Daisy must be attached"),
            (profile["requires_sd"], "sd", "SD card readiness must be confirmed"),
        ):
            if required and not equipment.get(key):
                blockers.append(label)
        if equipment.get("clock") != "1x":
            blockers.append("Real-device technical validation requires the 1x real-time clock")
        if not input_confirmed:
            blockers.append("Confirmation that the electrodes are on the phantom and the live traces vary is required")
        if blockers:
            raise TechnicalWorkflowError("; ".join(blockers))
        identity = "technical-" + uuid.uuid4().hex[:16]
        path = self._path(identity)
        path.mkdir(parents=True, exist_ok=False)
        (path / "publications").mkdir()
        state = {
            "schema_version": "technical_validation_guided_workflow_state.v1",
            "workflow_id": identity,
            "workflow_profile": profile_id,
            "purpose": "TECHNICAL_VALIDATION",
            "evidence_class": "TECHNICAL_VALIDATION_QC",
            "status": "queued",
            "active_step": "Starting the first explicitly confirmed recording",
            "step_number": 1,
            "step_count": len(profile["run_slots"]),
            "equipment": dict(equipment),
            "input_type": profile["input_type"],
            "clock_mode": "1x",
            "run_slots": list(profile["run_slots"]),
            "completed_run_ids": [],
            "current_run_id": None,
            "current_run_slot": profile["run_slots"][0],
            "blocking_reasons": [],
            "failures": [],
            "publication": None,
            "candidate_only": profile_id == "technical_validation_cyton_daisy_timing.v1",
            "investigator_approval_required": True,
            "operational_threshold_authority_created": False,
            "scientific_outputs_created": False,
            "formal_slot_effect": "none",
            "progress": (
                {
                    "wireless": "waiting", "sd": "waiting", "alignment": "waiting",
                    "elapsed_s": 0.0, "duration_s": 25.0, "stage": "queued",
                }
                if profile_id == "technical_validation_cyton_daisy_timing.v1" else None
            ),
            "approved_operational_thresholds": "absent_or_checked_by_main_authority",
            "phantom_contact_policy": {"status": "not_applicable", "approval_effect": "none"},
            "created_at": _now(),
            "updated_at": _now(),
        }
        self.save(identity, state)
        return state

    def mark_start_blocked(self, workflow_id: str, reason: str) -> dict[str, Any]:
        state = self.status(workflow_id)
        state.update(
            status="blocked", active_step="Recording did not start",
            blocking_reasons=[str(reason)], updated_at=_now(),
        )
        self.save(workflow_id, state)
        return state

    def stop_incomplete(self, workflow_id: str, *, reason: str) -> dict[str, Any]:
        state = self.status(workflow_id)
        if state.get("status") not in {"queued", "running", "awaiting_sd"}:
            raise TechnicalWorkflowError("This hardware workflow is not running")
        state.update(
            status="incomplete",
            active_step="Stopped safely; incomplete evidence is inconclusive",
            blocking_reasons=[str(reason)],
            result={
                "status": "inconclusive",
                "candidate_available": False,
                "scientific_outputs_created": False,
                "formal_slot_effect": "none",
            },
            updated_at=_now(),
        )
        self.save(workflow_id, state)
        return state



__all__ = [
    "PROFILES", "TechnicalValidationWorkflowService", "TechnicalWorkflowError",
]
