"""Backend-owned acquisition-purpose selection and confirmation."""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from eeg.contracts.acquisition import purpose_evidence_fields
from eeg.contracts.purpose import (
    AcquisitionPurpose,
    PURPOSE_POLICIES,
    RuntimePurposeState,
    normalize_acquisition_purpose,
)


@dataclass(frozen=True)
class PurposeSnapshot:
    purpose: AcquisitionPurpose
    selected_at: str
    revision: int
    policy: dict
    evidence_fields: dict

    def to_dict(self) -> dict:
        return {
            "schema_version": "acquisition_purpose_snapshot.v1",
            "purpose": self.purpose.value,
            "selected_at": self.selected_at,
            "revision": self.revision,
            "policy": dict(self.policy),
            **self.evidence_fields,
        }


class AcquisitionPurposeController:
    """Own the process-local selector; startup is always UNSELECTED."""

    def __init__(self, *, challenge_ttl_s: float = 120.0, study_state=None) -> None:
        self._lock = threading.RLock()
        self._purpose: AcquisitionPurpose | None = None
        self._selected_at: str | None = None
        self._revision = 0
        self._active_run_id: str | None = None
        self._challenge_ttl_s = float(challenge_ttl_s)
        self._challenge: tuple[str, float] | None = None
        self._study_state = study_state

    def status(self) -> dict:
        with self._lock:
            purpose = self._purpose
            return {
                "schema_version": "acquisition_purpose_status.v1",
                "runtime_state": purpose.value if purpose else RuntimePurposeState.UNSELECTED.value,
                "purpose": purpose.value if purpose else None,
                "selected_at": self._selected_at,
                "revision": self._revision,
                "active_run_id": self._active_run_id,
                "mutable": self._active_run_id is None,
                "main_experiment_acquisition_allowed": bool(
                    self._study_state
                    and self._study_state.status()["purpose_permissions"]["MAIN_EXPERIMENT"]
                ),
                "study_phase": (
                    self._study_state.status()["study_phase"] if self._study_state else None
                ),
                **(purpose_evidence_fields(purpose) if purpose else {}),
            }

    def select(self, purpose: str | AcquisitionPurpose) -> dict:
        selected = normalize_acquisition_purpose(purpose)
        if self._study_state is not None:
            self._study_state.assert_acquisition_allowed(selected)
        with self._lock:
            self._ensure_mutable()
            if selected is AcquisitionPurpose.PIPELINE_TEST:
                token = secrets.token_urlsafe(32)
                self._challenge = (token, time.monotonic() + self._challenge_ttl_s)
                return {
                    "schema_version": "pipeline_test_confirmation_challenge.v1",
                    "status": "confirmation_required",
                    "purpose": selected.value,
                    "confirmation_token": token,
                    "expires_in_s": self._challenge_ttl_s,
                    "single_use": True,
                }
            self._apply(selected)
            return self.status()

    def confirm_pipeline_test(self, confirmation_token: str) -> dict:
        with self._lock:
            self._ensure_mutable()
            challenge = self._challenge
            self._challenge = None
            if challenge is None:
                raise ValueError("no PIPELINE_TEST confirmation is pending")
            token, deadline = challenge
            if time.monotonic() > deadline:
                raise ValueError("PIPELINE_TEST confirmation has expired")
            if not secrets.compare_digest(token, str(confirmation_token)):
                raise ValueError("PIPELINE_TEST confirmation token is invalid")
            self._apply(AcquisitionPurpose.PIPELINE_TEST)
            return self.status()

    def activate_main_experiment_for_server(self) -> dict:
        """Activate MAIN_EXPERIMENT only for the dedicated backend boundary."""

        if self._study_state is not None:
            self._study_state.assert_acquisition_allowed(
                AcquisitionPurpose.MAIN_EXPERIMENT
            )
        with self._lock:
            self._ensure_mutable()
            self._apply(AcquisitionPurpose.MAIN_EXPERIMENT)
            return self.status()

    def clear(self) -> dict:
        with self._lock:
            self._ensure_mutable()
            self._purpose = None
            self._selected_at = None
            self._challenge = None
            self._revision += 1
            return self.status()

    def snapshot_for_attempt(self, run_id: str) -> PurposeSnapshot:
        with self._lock:
            if self._purpose is None:
                raise RuntimeError("Select an acquisition purpose before starting a Run")
            if self._active_run_id is not None:
                raise RuntimeError("Acquisition purpose is already locked by an active attempt")
            if self._study_state is not None:
                self._study_state.assert_acquisition_allowed(self._purpose)
            self._active_run_id = str(run_id)
            return PurposeSnapshot(
                purpose=self._purpose,
                selected_at=str(self._selected_at),
                revision=self._revision,
                policy=PURPOSE_POLICIES[self._purpose].to_dict(),
                evidence_fields=purpose_evidence_fields(self._purpose),
            )

    def selected_snapshot(self) -> PurposeSnapshot:
        """Return the selected policy without locking it to a Run yet."""
        with self._lock:
            if self._purpose is None:
                raise RuntimeError("Select an acquisition purpose before starting a Run")
            if self._study_state is not None:
                self._study_state.assert_acquisition_allowed(self._purpose)
            return PurposeSnapshot(
                purpose=self._purpose,
                selected_at=str(self._selected_at),
                revision=self._revision,
                policy=PURPOSE_POLICIES[self._purpose].to_dict(),
                evidence_fields=purpose_evidence_fields(self._purpose),
            )

    def finish_attempt(self, run_id: str) -> None:
        with self._lock:
            if self._active_run_id == str(run_id):
                self._active_run_id = None

    def _ensure_mutable(self) -> None:
        if self._active_run_id is not None:
            raise RuntimeError("Acquisition purpose is immutable during an active attempt")

    def _apply(self, purpose: AcquisitionPurpose) -> None:
        self._purpose = purpose
        self._selected_at = datetime.now(timezone.utc).isoformat()
        self._revision += 1
        self._challenge = None
