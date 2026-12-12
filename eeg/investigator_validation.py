"""Ordinary investigator decisions for Diagnostic technical validation.

This module deliberately owns no scientific calculation.  It records human
applicability, evidence-selection and approval decisions while leaving the
source validation results and candidate policy files unchanged.
"""

from __future__ import annotations

import json
import math
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.impedance_method_authority import (
    APPROVAL_BASIS_FIELD,
    PHYSICAL_VALIDATIONS,
    ImpedanceMethodAuthorityError,
    approval_disclosure,
    load_active_impedance_method_authority,
)
from eeg.operational_qc.thresholds import REQUIRED_THRESHOLDS
from eeg.phantom_impedance_policy import (
    PhantomImpedancePolicyError,
    load_active_phantom_impedance_policy,
)
from eeg.study_config import StudyConfigError, validate_signer_name
from eeg.study_config import load as load_study_config


SCHEMA_VERSION = "experiment1_investigator_validation_state.v1"
DRIFT_EVENT_SCHEMA_VERSION = "experiment1_protocol_signature_drift_event.v1"
REARM_RESIGN_EVENT = "resigned_identical_content"
# B1 (BLOCKER B1 the records-and-signing audit) a
# "refresh_settling" approval whose "source" is in this tuple needs no
# technical_validation_refresh_settling.v1 evidence-selection entry at all
# to be treated as current -- current_approval above has already
# re-validated it against the live headset-response-check projection
# ("headset_response_check"/
# _refresh_settling_matches_signed_headset_check) before returning a
# non-None record. approved_refresh_stabilization_duration below used to
# special-case only "fixed_window_config", so a correctly, currently signed
# approval fell through to the OLD evidence-selection check (which a
# signature never populates) and was silently reported as absent --
# this is what made Main unreachable even with a correct signature.
# P6 (pre-freeze batch, inventory cluster 5) the old evidence-selection path
# (retired Workflow 5, the empirical refresh-settling collector) is deleted,
# so this tuple is now the ONLY settling source any reader accepts; a
# refresh_settling record of any other source -- including a source-less line
# of the retired empirical shape still on disk -- is never current.
REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES = ("headset_response_check",)
# The technical-
# validation set is written only by the Protocol signature
# (approve_protocol_snapshot, "technical_validation_set" item, source
# "protocol_signing_snapshot"). The retired unsigned writer
# (approve_technical_validation_set), its legacy component list (which still
# named the deleted dry and phantom-reversal workflows) and the per-component
# Diagnostics projection are deleted; an unsigned set record still on disk is
# never current (current_technical_validation_set fails closed).
THRESHOLD_MEANINGS = {
    "sync_anchors_min_count": "Smallest acceptable count of valid synchronization anchors",
    "anchor_temporal_span_min_s": "Smallest time span covered by synchronization anchors",
    "effective_sd_rate_min_hz": "Lowest acceptable effective SD sample rate",
    "effective_sd_rate_max_hz": "Highest acceptable effective SD sample rate",
    "absolute_drift_max_ppm": "Largest permitted live-stream loss rate (live-stream rows lost compared with the card, per million; not the board's clock against the computer's)",
    "residual_rms_max_s": "Largest permitted synchronization residual RMS",
    "median_absolute_residual_max_s": "Largest permitted median absolute synchronization residual",
    "p95_absolute_residual_max_s": "Largest permitted 95th-percentile absolute residual",
    "absolute_residual_max_s": "Largest permitted individual absolute residual",
    "changed_rate_boundary_timeout_max_s": "Longest permitted changed-refresh boundary",
    "same_rate_boundary_timeout_max_s": "Longest permitted same-refresh boundary",
    "adb_verification_timeout_max_s": "Longest permitted ADB refresh verification, measured from the refresh command to the headset's first matching read",
    "screenshot_timeout_max_s": "Longest permitted screenshot capture (checked on the Run's record after the Run, not during it)",
    "marker_timestamp_readiness_timeout_max_s": "Longest permitted wait for marker timestamp readiness (checked on the Run's record after the Run, not during it)",
    "post_restoration_settling_interval_min_s": "Smallest settling wait at each condition boundary, after the headset's white screen is restored",
}


class InvestigatorValidationError(ValueError):
    """Raised when an investigator decision is incomplete or inconsistent."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _identifier(prefix: str) -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"


def _project_commit(repository: Path) -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repository, check=True,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "not_available"


def _positive_duration(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvestigatorValidationError("Approved stabilization duration must be numeric")
    duration = float(value)
    if not math.isfinite(duration) or duration <= 0 or duration > 30:
        raise InvestigatorValidationError(
            "Approved stabilization duration must be finite, greater than 0, and no more than 30 seconds"
        )
    return duration


def impedance_method_approval_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """D2: what an impedance-method approval states about how the method was approved.

    Read from the method record only: its basis, each check's status and reason,
    and one plain statement (``approval_disclosure``). "Approved doesn't mean
    validated" (the human researcher), so an approval without empirical validation
    says so in words, with the three reasons.
    """

    disclosure = approval_disclosure(record)
    return {
        APPROVAL_BASIS_FIELD: record.get(APPROVAL_BASIS_FIELD),
        "empirical_validation": {name: record[name]["status"] for name in PHYSICAL_VALIDATIONS},
        "empirical_validation_reasons": {
            name: record[name].get("reason") for name in PHYSICAL_VALIDATIONS if record[name].get("reason")
        },
        "operational_acceptance_statement": (
            "Method " + disclosure
            if disclosure is not None
            else (
                f"Investigator accepts the method for this study (method record status: "
                f"{record.get('status')}); this does not claim empirical validation was completed."
            )
        ),
    }


class InvestigatorValidationService:
    """Persist small human-readable decision records outside evidence roots."""

    def __init__(
        self,
        root: str | Path,
        *,
        repository_root: str | Path | None = None,
        commit_provider: Callable[[], str] | None = None,
        result_resolver: Callable[[str], Mapping[str, Any]] | None = None,
    ) -> None:
        self.root = Path(root).resolve(strict=False)
        self.repository_root = Path(repository_root or Path(__file__).resolve().parents[1]).resolve(strict=False)
        self.commit_provider = commit_provider or (lambda: _project_commit(self.repository_root))
        self.result_resolver = result_resolver
        self.protocol_snapshot_provider: Callable[[], Mapping[str, Any]] | None = None
        # Dead-ends fix: the live, non-mutating currency check
        # (ProtocolSigningService.currency), wired by the signing service.
        # Gates call it through eeg.protocol_signing.live_signature_refusal.
        self.protocol_currency_provider: Callable[[], Mapping[str, Any]] | None = None
        self.path = self.root / "investigator_validation.v1.json"
        # Append-only drift log (one JSON object per line), kept apart from
        # the main store so a gate on a worker thread can append without a
        # load-change-save of that store.
        self.drift_events_path = self.root / "protocol_signature_drift_events.v1.jsonl"
        self._drift_lock = threading.Lock()
        self._drift_last: dict[str, tuple[str, str | None]] | None = None
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "software_applicability": [],
            "result_applicability": [],
            "approvals": [],
            "protocol_signatures": [],
            "updated_at": None,
        }

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return self._empty()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InvestigatorValidationError("Investigator validation state is unreadable") from exc
        if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
            raise InvestigatorValidationError("Investigator validation state schema is unsupported")
        # Additive OF-04/05 history.  Existing v1 stores remain readable and
        # acquire this list on their next write; signatures are never folded
        # into or substituted for the older approval history.
        value.setdefault("protocol_signatures", [])
        return value

    def _save(self, value: dict[str, Any]) -> None:
        value["updated_at"] = _now()
        atomic_write_json(self.path, value, canonical=False)

    @staticmethod
    def _retire_current(records: list[dict[str, Any]], *, kind: str, reason: str = "superseded") -> None:
        for record in records:
            if record.get("kind") == kind and record.get("current") is True:
                record["current"] = False
                record["superseded_at"] = _now()
                record["superseded_reason"] = reason

    @staticmethod
    def _current(records: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
        matches = [record for record in records if record.get("kind") == kind and record.get("current") is True]
        return matches[-1] if matches else None

    @classmethod
    def _invalidate_technical_set(cls, state: dict[str, Any], reason: str) -> None:
        cls._retire_current(state["approvals"], kind="technical_validation_set", reason=reason)

    def decide_software_applicability(
        self,
        *,
        validation_id: str,
        validated_commit: str,
        action: str,
        acknowledged: bool,
        rationale: str = "",
    ) -> dict[str, Any]:
        if action not in {"carry_forward", "revalidation_required"}:
            raise InvestigatorValidationError("Unsupported software applicability action")
        if not acknowledged:
            raise InvestigatorValidationError("Investigator acknowledgement is required")
        state = self.load()
        records = state["software_applicability"]
        self._retire_current(records, kind="software_applicability", reason="later applicability decision")
        record = {
            "kind": "software_applicability",
            "applicability_id": _identifier("software_applicability"),
            "previous_validation_record_id": str(validation_id),
            "validated_commit": str(validated_commit),
            "current_commit": self.commit_provider(),
            "investigator_action": action,
            "rationale": str(rationale or "").strip(),
            "statement": (
                "Investigator judged prior software-validation evidence applicable to the current software."
                if action == "carry_forward"
                else "Investigator marked software revalidation required."
            ),
            "tests_rerun": False,
            "timestamp": _now(),
            "current": True,
        }
        records.append(record)
        self._invalidate_technical_set(state, "software applicability changed")
        self._save(state)
        return record

    def software_applicability(self, *, validation_id: str | None, validated_commit: str | None, current_commit: str) -> dict[str, Any]:
        current = self._current(self.load()["software_applicability"], "software_applicability")
        applicable = bool(
            current
            and current.get("previous_validation_record_id") == validation_id
            and current.get("validated_commit") == validated_commit
            and current.get("current_commit") == current_commit
        )
        exact_match = bool(validated_commit and validated_commit == current_commit)
        if applicable and current.get("investigator_action") == "carry_forward":
            return {"status": "accepted", "exact_match": exact_match, "decision": current}
        if applicable and current.get("investigator_action") == "revalidation_required":
            return {"status": "revalidation_requested", "exact_match": exact_match, "decision": current}
        if exact_match:
            return {"status": "current", "exact_match": True, "decision": None}
        return {"status": "review_required", "exact_match": False, "decision": current if applicable else None}

    def decide_result_applicability(
        self,
        *,
        result_id: str,
        workflow_profile: str,
        produced_commit: str | None,
        action: str,
        rationale: str = "",
    ) -> dict[str, Any]:
        if action not in {"use", "supersede", "revalidation_required"}:
            raise InvestigatorValidationError("Unsupported saved-result applicability action")
        state = self.load()
        records = state["result_applicability"]
        if action == "use" and self.result_resolver is not None:
            authority = self.result_resolver(str(result_id))
            if (
                authority.get("workflow_profile") != str(workflow_profile)
                or authority.get("eligible") is not True
            ):
                raise InvestigatorValidationError(
                    "Result is not eligible for current validation evidence: "
                    + str(authority.get("reason") or "saved result is not eligible")
                )
        if action == "use":
            self._retire_current(records, kind=workflow_profile, reason="another result selected")
        else:
            for record in records:
                if record.get("kind") == workflow_profile and record.get("result_id") == result_id:
                    record["current"] = False
                    record["superseded_at"] = _now()
                    record["superseded_reason"] = action
        record = {
            "kind": str(workflow_profile),
            "decision_id": _identifier("evidence_decision"),
            "result_id": str(result_id),
            "produced_git_commit": produced_commit,
            "current_git_commit": self.commit_provider(),
            "investigator_action": action,
            "rationale": str(rationale or "").strip(),
            "timestamp": _now(),
            "current": action == "use",
        }
        records.append(record)
        self._invalidate_technical_set(state, "selected validation evidence changed")
        self._save(state)
        return record

    def result_applicability(self, *, result_id: str, workflow_profile: str, produced_commit: str | None) -> dict[str, Any]:
        current_commit = self.commit_provider()
        records = self.load()["result_applicability"]
        matching = [record for record in records if record.get("result_id") == result_id]
        latest = matching[-1] if matching else None
        selected = self._current(records, workflow_profile)
        if latest and latest.get("investigator_action") == "revalidation_required":
            status = "not_accepted"
        elif latest and latest.get("investigator_action") == "supersede":
            status = "superseded"
        elif selected and selected.get("result_id") == result_id:
            status = "current"
        else:
            status = "review_recommended"
        return {
            "status": status,
            "current_evidence": status == "current",
            "produced_commit": produced_commit,
            "current_commit": current_commit,
            "git_match": bool(produced_commit and produced_commit == current_commit),
            "decision": latest,
        }

    def approved_hardware_system_test_refresh_settling_duration(
        self, *, proposal: Mapping[str, Any] | None = None,
    ) -> float | None:
        """The hardware-system-test / rehearsal settling window: the value of
        the current signed ``refresh_settling`` line (re-validated against
        the live projection by
        :meth:`current_hardware_system_test_signed_refresh_settling_approval`),
        or ``None``. ``proposal`` is accepted for call-site compatibility and
        ignored: the retired fixed-window proposal/approval kind
        (``hardware_system_test_refresh_settling``, ``approve_hardware_system_
        test_refresh_settling``) was deleted in the Pre-run clean-up, so nothing reads or writes it any more."""

        signed_record = self.current_hardware_system_test_signed_refresh_settling_approval()
        if signed_record is None:
            return None
        return float(signed_record["approved_value_s"])

    def _approve(
        self,
        kind: str,
        fields: Mapping[str, Any],
        *,
        rationale: str,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        state = self.load()
        records = state["approvals"]
        self._retire_current(records, kind=kind)
        approved_at = timestamp or _now()
        record = {
            "kind": kind,
            "approval_id": _identifier(f"{kind}_approval"),
            **dict(fields),
            "rationale": str(rationale or "").strip(),
            "approved_timestamp": approved_at,
            "current_application_commit": self.commit_provider(),
            "current": True,
        }
        records.append(record)
        if kind != "technical_validation_set":
            self._invalidate_technical_set(state, f"{kind} approval changed")
        self._save(state)
        return record

    @staticmethod
    def _approval_fields_from_protocol_snapshot(
        kind: str, content: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Build one approval line from the already server-verified snapshot.

        This is the transaction-safe counterpart of the individual approval
        writers: it uses the same kinds and provenance fields, but does not
        save between lines.  ``approve_protocol_snapshot`` appends every line
        and the signature document with one final atomic write.
        """

        items = {
            str(item.get("kind")): item
            for item in content.get("approval_items", [])
            if isinstance(item, Mapping)
        }
        item = items.get(kind) or {}
        if kind == "refresh_settling":
            rule = content.get("fixed_settling_rule") or {}
            # Pre-run clean-up: a signed
            # ``refresh_settling`` line is written AS, from the headset
            # response check record the snapshot being signed carries. It no
            # longer falls back to ``source="fixed_window_config"`` /
            # ``decision=""`` (the fixed 1.5 s constant) when the rule
            # says something else: a snapshot whose rule is not the
            # headset-response-check rule, or that names no check record, is
            # refused here, so no -shaped line can come out of the
            # Protocol-signing path. (The legacy diagnostics-harness writer
            # ``approve_fixed_refresh_settling`` is a separate, unchanged path.)
            if rule.get("source") != "headset_response_check" or rule.get("decision") != "D-50":
                raise InvestigatorValidationError(
                    "The settling window must come from the headset response check "
                    "(run it on Preparation, step 4); the old fixed 1.5 s window is not signable"
                )
            if not rule.get("record_id") or not rule.get("digest"):
                raise InvestigatorValidationError(
                    "The headset response check record this signature rests on is missing"
                )
            value = _positive_duration(rule.get("value_s"))
            return {
                "source": "headset_response_check",
                "decision": "D-50",
                "purpose": (
                    "main"
                    if (content.get("device_provenance") or {}).get("main_eligible") is True
                    else "rehearsal_or_hardware_system_test"
                ),
                "candidate_value_s": value,
                "approved_value_s": value,
                "policy_statement": rule.get("provenance"),
                "record_id": rule.get("record_id"),
                "candidate_digest": rule.get("digest"),
            }
        if kind == "impedance_method":
            # D2: when the signed digest is the live record's own, the approval
            # states that record's basis and reasons. Otherwise a protocol
            # signature records no empirical-validation evidence; say so
            # explicitly (fail closed) rather than omit the key, which crashed
            # MainExperimentAuthority.status.
            try:
                live = load_active_impedance_method_authority()
            except ImpedanceMethodAuthorityError:
                live = None
            facts = (
                impedance_method_approval_facts(live)
                if live is not None and live.get("digest") == item.get("digest")
                else {"empirical_validation": {name: "not_recorded" for name in PHYSICAL_VALIDATIONS}}
            )
            return {
                "method_id": item.get("record_id"),
                "candidate_digest": item.get("digest"),
                "source": "protocol_signing_snapshot",
                **facts,
            }
        if kind == "phantom_contact_policy":
            policy = content.get("frozen_contact_policy") or {}
            return {
                "policy_id": policy.get("policy_id"),
                "candidate_digest": policy.get("digest"),
                "units": policy.get("units"),
                "approved_values": dict(policy.get("limits") or {}),
                "scope": "EXPERIMENT 1 PHANTOM / WATERMELON ONLY",
                "source": "protocol_signing_snapshot",
            }
        if kind == "operational_qc_policy":
            quality = (content.get("evidence") or {}).get("quality_limits") or {}
            return {
                "source_record_id": quality.get("evidence_id"),
                "source_record_digest": quality.get("digest"),
                "thresholds": dict(quality.get("thresholds") or {}),
                "source": "protocol_signing_snapshot",
                # absent for an emulator-scoped signature -- the
                # record was not recorded, and nothing is fabricated here.
                "not_recorded": not quality.get("evidence_id"),
            }
        if kind == "technical_validation_set":
            evidence = content.get("evidence") or {}
            return {
                "required_components": [
                    "operational_qc_policy",
                    "technical_validation_cyton_daisy_timing.v1",
                    "phantom_contact_policy",
                    "refresh_settling",
                ],
                "evidence": dict(evidence),
                "source": "protocol_signing_snapshot",
            }
        raise InvestigatorValidationError(f"Unsupported protocol approval item: {kind}")

    def approve_protocol_snapshot(
        self,
        *,
        snapshot: Mapping[str, Any],
        name: str,
        timestamp: str,
    ) -> dict[str, Any]:
        """Atomically append all approval lines and one signature.

        There is exactly one call to :meth:`_save`; a failure while building
        any line leaves both approvals and signature history untouched.
        """

        try:
            signer = validate_signer_name(name)
        except ValueError as exc:
            raise InvestigatorValidationError(str(exc)) from exc
        content = snapshot.get("content") if isinstance(snapshot, Mapping) else None
        if not isinstance(content, Mapping):
            raise InvestigatorValidationError("Protocol signing snapshot is invalid")
        items = content.get("approval_items")
        if not isinstance(items, list) or not items:
            raise InvestigatorValidationError("Protocol signing snapshot lists no approval items")

        provenance = content.get("device_provenance")
        provenance = dict(provenance) if isinstance(provenance, Mapping) else {}
        state = self.load()
        records = state["approvals"]
        approval_ids: list[str] = []
        written: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            kind = str((item or {}).get("kind") or "") if isinstance(item, Mapping) else ""
            if not kind or kind in seen:
                raise InvestigatorValidationError("Protocol approval items must have unique kinds")
            seen.add(kind)
            fields = self._approval_fields_from_protocol_snapshot(kind, content)
            self._retire_current(records, kind=kind, reason="superseded by atomic protocol signature")
            record = {
                "kind": kind,
                "approval_id": _identifier(f"{kind}_approval"),
                **fields,
                "rationale": "Approved in the atomic Protocol review and signature.",
                "approved_by": signer,
                "approved_timestamp": timestamp,
                "current_application_commit": self.commit_provider(),
                "current": True,
                "signature_scope": provenance.get("signature_scope"),
                "emulator_sourced": provenance.get("emulator_sourced"),
            }
            records.append(record)
            written.append(record)
            approval_ids.append(record["approval_id"])

        # Bind the set line to the exact records produced in this same
        # transaction, rather than whatever happened to be current before it.
        for record in written:
            if record["kind"] == "technical_validation_set":
                record["selected_records"] = {
                    row["kind"]: row["approval_id"]
                    for row in written
                    if row["kind"] != "technical_validation_set"
                }

        signatures = state["protocol_signatures"]
        for previous in signatures:
            if previous.get("current") is True:
                previous["current"] = False
                previous["invalidated_at"] = timestamp
                previous["invalidation_reason"] = "A newer protocol signature was recorded."
        signature = {
            "signature_id": _identifier("protocol_signature"),
            "snapshot_id": str(snapshot.get("snapshot_id") or ""),
            "snapshot": dict(snapshot),
            "name": signer,
            "at": timestamp,
            "approval_ids": approval_ids,
            "signature_scope": provenance.get("signature_scope"),
            "emulator_sourced": provenance.get("emulator_sourced"),
            "current": True,
            "invalidation_reason": None,
        }
        signatures.append(signature)
        self._save(state)
        return signature

    def latest_protocol_signature(self) -> dict[str, Any] | None:
        signatures = self.load().get("protocol_signatures") or []
        return dict(signatures[-1]) if signatures else None

    def protocol_signature_generation(self) -> str | None:
        latest = self.latest_protocol_signature()
        return str(latest.get("signature_id")) if latest else None

    def protocol_signature_drift_events(self) -> list[dict[str, Any]]:
        """Every logged drift event, oldest first (unreadable lines skipped)."""

        events: list[dict[str, Any]] = []
        try:
            lines = self.drift_events_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return events
        for line in lines:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                events.append(value)
        return events

    def record_protocol_signature_currency(
        self,
        signature_id: str | None,
        *,
        drifted: bool,
        reason: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, Any] | None:
        """Dead-ends fix (row 2) log a live drift as
        an EVENT, never as an invalidation of the signature. One event per
        transition of one signature: ``drift_seen`` when a drift (or a new
        drift reason) is first seen, ``drift_cleared`` when the live facts
        match the signed ones again. Returns the event written, or None."""

        if not signature_id:
            return None
        with self._drift_lock:
            if self._drift_last is None:
                last: dict[str, tuple[str, str | None]] = {}
                for event in self.protocol_signature_drift_events():
                    key = event.get("signature_id")
                    # Only the drift transitions; a Re-arm re-sign event (below)
                    # shares the log but is not a drift state.
                    if key and event.get("event") in ("drift_seen", "drift_cleared"):
                        last[str(key)] = (str(event.get("event")), event.get("reason"))
                self._drift_last = last
            previous = self._drift_last.get(str(signature_id))
            if drifted:
                if previous == ("drift_seen", reason):
                    return None
                kind = "drift_seen"
            else:
                if previous is None or previous[0] != "drift_seen":
                    return None
                kind = "drift_cleared"
                reason = None
            event = {
                "schema_version": DRIFT_EVENT_SCHEMA_VERSION,
                "event": kind,
                "signature_id": str(signature_id),
                "reason": reason,
                "at": timestamp or _now(),
            }
            with self.drift_events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
            self._drift_last[str(signature_id)] = (kind, reason)
            return event

    def record_protocol_signature_rearm_resign(
        self,
        signature_id: str | None,
        *,
        campaign_id: str | None,
        frozen_signature_id: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, Any] | None:
        """a Re-arm of a paused campaign
        accepted a re-signed protocol whose signed content is identical to the one
        the campaign started with. Written ONCE per (campaign, new signature) to
        the same append-only event log as the drift events; never into the
        campaign's frozen identity, which keeps the original ``signature_id``.
        Returns the event written, or None (already logged, or no ids)."""

        if not signature_id or not campaign_id:
            return None
        with self._drift_lock:
            for event in self.protocol_signature_drift_events():
                if (event.get("event") == REARM_RESIGN_EVENT
                        and event.get("signature_id") == str(signature_id)
                        and event.get("campaign_id") == str(campaign_id)):
                    return None
            event = {
                "schema_version": DRIFT_EVENT_SCHEMA_VERSION,
                "event": REARM_RESIGN_EVENT,
                "signature_id": str(signature_id),
                "campaign_id": str(campaign_id),
                "frozen_signature_id": str(frozen_signature_id) if frozen_signature_id else None,
                "message": (
                    f"re-signed with identical content: signature {signature_id} accepted "
                    f"for campaign {campaign_id} at Resume"
                ),
                "at": timestamp or _now(),
            }
            with self.drift_events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
            return event

    def supersede_approval(self, approval_id: str, *, rationale: str = "") -> dict[str, Any]:
        state = self.load()
        for record in state["approvals"]:
            if record.get("approval_id") == approval_id:
                record["current"] = False
                record["superseded_at"] = _now()
                record["superseded_reason"] = str(rationale or "Investigator superseded approval")
                if record.get("kind") != "technical_validation_set":
                    self._invalidate_technical_set(state, f"{record.get('kind')} approval superseded")
                self._save(state)
                return record
        raise InvestigatorValidationError("Approval record was not found")

    def selected_evidence(self) -> dict[str, dict[str, Any]]:
        records = self.load()["result_applicability"]
        selected: dict[str, dict[str, Any]] = {}
        for record in records:
            if record.get("current") is True and record.get("investigator_action") == "use":
                selected[str(record["kind"])] = record
        return selected

    # The two stored kinds whose approval now lives in config/study_config.yaml
    # instead of being written into this service's own JSON store (see the
    # disposition note on the deleted approve_* writers above).
    _CONFIG_BACKED_KINDS = ("impedance_method", "phantom_contact_policy")

    def current_approval(self, kind: str) -> dict[str, Any] | None:
        record = self._current(self.load()["approvals"], kind)
        if record is not None:
            if kind == "refresh_settling":
                # (confirmed by the operator) every
                # existing caller of ``current_approval("refresh_settling")``
                # (``approved_refresh_stabilization_duration``,
                # ``MainExperimentAuthority.status``/
                # ``_attempt_authority_snapshot``, ``eeg/routes_arm.py``'s
                # Arm step 6) is Main-purpose-scoped -- see
                # ``_validated_refresh_settling_record`` below for the shared
                # source/purpose re-validation this and the
                # hardware-system-test reader
                # (``current_hardware_system_test_signed_refresh_settling_
                # approval``) both build on, scoped to a different
                # ``allowed_purposes`` tuple each.
                record = self._validated_refresh_settling_record(
                    record, allowed_purposes=("main",), require_purpose=True,
                )
                if record is None:
                    return None
            return record
        if kind in self._CONFIG_BACKED_KINDS:
            return self._config_backed_approval(kind)
        return None

    def _validated_refresh_settling_record(
        self, record: Mapping[str, Any], *, allowed_purposes: tuple[str, ...],
        require_purpose: bool = False,
    ) -> dict[str, Any] | None:
        """Shared re-validation for a stored ``refresh_settling`` record,
        purpose-scoped by ``allowed_purposes``.

        Item 3 phase 2: factored out of ``current_approval`` so the
        Main-purpose reader there and the hardware-system-test/rehearsal
        reader below (``current_hardware_system_test_signed_refresh_settling_
        approval``) share the exact same source-specific evidence checks
        (headset-response-check re-validation; the fixed window is
        retired and never current) and differ only in which ``purpose`` value(s) they
        accept -- the same asymmetry already established for the Main
        reader, applied the other way for hardware-system-test.
        """

        # Pre-run clean-up: the
        # fixed window is no longer re-validated by anything. P6 (pre-freeze
        # batch, inventory cluster 5) the SOURCE-LESS line of the retired
        # empirical shape (Workflow 5's collector, deleted) is no
        # longer accepted by the Main reader either. A line counts only when
        # its source is ``headset_response_check`` AND it re-validates against
        # the live projection (value, pinned record id + digest
        # decision). ``fixed_window_config``, a source-less line and
        # any other source: never current, for every reader.
        if record.get("source") != "headset_response_check":
            return None
        if not self._refresh_settling_matches_signed_headset_check(record):
            return None
        # The Main reader fails CLOSED
        # (``require_purpose=True``). A record with no ``purpose`` (the shape
        # the retired refresh-settling side-door route wrote, unsigned) is
        # never accepted for Main; only a signed line carrying
        # ``purpose="main"`` is. The hardware-system-test reader keeps its
        # existing fail-open-on-absence behaviour (out of this finding's
        # scope).
        purpose = record.get("purpose")
        if purpose is None:
            if require_purpose:
                return None
        elif purpose not in allowed_purposes:
            return None
        return record

    def current_hardware_system_test_signed_refresh_settling_approval(
        self,
    ) -> dict[str, Any] | None:
        """The -signed counterpart of ``current_approval("refresh_
        settling")``, scoped to hardware-system-test/rehearsal purpose
        instead of Main.

        Item 3 phase 2: the fixed-window hardware-system-test route
        (``approve_hardware_system_test_refresh_settling`` /
        ``POST /api/pre-run/hardware-system-test/refresh-settling-approval``)
        was retired in an earlier round (first to a 410 stub, then removed
        outright before the freeze), and nothing else writes the
        distinct ``hardware_system_test_refresh_settling`` kind any more --
        leaving Arm step 5 permanently blocked. This reader accepts the
        SAME current, signed ``refresh_settling`` line already writes
        for a non-Main-scoped Protocol-page signature
        (``purpose="rehearsal_or_hardware_system_test"``,
        ``_approval_fields_from_protocol_snapshot`` above), re-validated the
        same way the Main reader re-validates its own signature (still
        checked against the live headset-response-check record or the fixed
        config value; a stale signature still refuses), just scoped to the
        opposite purpose.

        Final review 2d-B1 /: a signature taken on REAL hardware is
        ``main_eligible`` and is therefore stored ``purpose="main"``, and a
        hardware system test runs on that same real hardware -- so this
        reader also accepts ``purpose="main"`` (still re-validated through
        the same current / fixed-config checks). The Main reader is
        unchanged and still refuses emulator-scoped lines.
        """

        record = self._current(self.load()["approvals"], "refresh_settling")
        if record is None:
            return None
        return self._validated_refresh_settling_record(
            record,
            allowed_purposes=("rehearsal_or_hardware_system_test", "main"),
        )

    def _refresh_settling_matches_signed_headset_check(self, record: Mapping[str, Any]) -> bool:
        """re-validate a stored ``refresh_settling`` approval whose
        ``source`` is ``"headset_response_check"`` against the live
        headset-response-check record, read the same way
        ``eeg/protocol_signing.py``'s ``ProtocolSigningService.
        _headset_settling_evidence`` already does -- via the wired
        ``protocol_snapshot_provider`` (``ProtocolSigningService.snapshot``),
        never re-derived here directly: this service has no access to live
        device state (``self.state.vr_device``) the way
        ``ProtocolSigningService`` does, and ``current_technical_
        validation_set`` above already establishes this same
        provider-mediated pattern for the atomic technical-validation-set
        kind. Returns ``False`` (never raises) on any missing provider,
        unreadable projection, a currently-blocked check, or a live
        record/value that no longer matches what this approval was signed
        against -- the same fail-closed convention every other approval
        re-validation in this module already uses.
        """

        if self.protocol_snapshot_provider is None:
            return False
        try:
            projection = self.protocol_snapshot_provider()
        except Exception:
            return False
        content = projection.get("content") if isinstance(projection, Mapping) else None
        rule = (content or {}).get("fixed_settling_rule") if isinstance(content, Mapping) else None
        if not isinstance(rule, Mapping):
            return False
        if rule.get("source") != "headset_response_check" or rule.get("blocked"):
            return False
        # line only: a stored line that says ``decision == ""`` is not
        # a line however its source reads.
        if record.get("decision") != "D-50" or rule.get("decision") != "D-50":
            return False
        try:
            live_value = _positive_duration(rule.get("value_s"))
            approved = _positive_duration(record.get("approved_value_s"))
        except InvestigatorValidationError:
            return False
        if not math.isclose(approved, live_value, rel_tol=0.0, abs_tol=1e-9):
            return False
        # Bind to the exact record the approval was signed against, not
        # merely a value that happens to still match by coincidence. BOTH
        # pins are required: a line missing either fails closed.
        pinned_record_id = record.get("record_id")
        pinned_digest = record.get("candidate_digest")
        if not pinned_record_id or not pinned_digest:
            return False
        if pinned_record_id != rule.get("record_id") or pinned_digest != rule.get("digest"):
            return False
        return True

    def _config_backed_approval(self, kind: str) -> dict[str, Any] | None:
        """Synthesise the record ``approve_impedance_method``/
        ``approve_phantom_policy`` used to write, from
        ``config/study_config.yaml``'s own approval line, for a stored kind
        no code path writes any more (stage 1). Returns ``None`` --
        never raises -- when the config file is unreadable/invalid or the
        relevant approval line is not (yet) approved, so every caller's
        existing "approval absent" handling applies unchanged; this mirrors
        Gate 3's own ``policy_check`` (``eeg/routes_pre_run.py``), which
        already fails closed the same way on a bad config file.

        G1: the
        returned record's ``candidate_digest`` is the config approval line's
        pinned ``record_digest`` (the record's own digest at the moment the
        approval line was authored) -- it is deliberately NOT re-derived from
        the record loaded here. Every existing reader that compares
        ``candidate_digest`` against a freshly loaded record's own ``digest``
        (``MainExperimentAuthority._attempt_authority_snapshot`` in
        ``eeg/acquisition/main_experiment.py``) therefore still does real
        work: if someone edits the underlying JSON record after this
        approval line is written, the pinned ``record_digest`` no longer
        matches the record's live ``digest``, and those readers report
        ``not_eligible`` / raise ``main_experiment_authority_snapshot_mismatch``
        exactly as they already do for the legacy stored-approval path (whose
        ``candidate_digest`` is likewise frozen at approval time, never
        re-derived). Deriving ``candidate_digest`` from the live record here
        instead would make that equality guard tautological -- both sides
        would always be read from the same file at (near-)the same moment --
        which was exactly G1.
        """

        config_key = {
            "impedance_method": "impedance_measurement_method",
            "phantom_contact_policy": "phantom_contact_policy",
        }[kind]
        try:
            config_approvals = load_study_config()["approvals"]
        except StudyConfigError:
            return None
        entry = config_approvals.get(config_key)
        if not isinstance(entry, Mapping) or not entry.get("approved"):
            return None
        # Stable across calls for as long as the config's own approval line
        # is unchanged -- this is what lets a durable record (a phantom
        # contact-qualification record, a frozen Main-attempt snapshot) keep
        # matching "the current approval" the same way an approval_id
        # written by the old _approve(...) primitive used to.
        approval_id = "study_config_approval:" + canonical_json_sha256(
            {"kind": kind, **entry}
        )
        common = {
            "kind": kind,
            "approval_id": approval_id,
            "rationale": "",
            "approved_timestamp": entry["date"],
            "current_application_commit": self.commit_provider(),
            "current": True,
            "source": "study_config",
            "approved_by": entry["by"],
        }
        if kind == "impedance_method":
            try:
                candidate = load_active_impedance_method_authority()
            except ImpedanceMethodAuthorityError:
                return None
            # D2: the basis, the three statuses and reasons, and the statement
            # come from the record ("approved by the investigator (<date>);
            # empirical validation not performed: <reasons>").
            return {
                **common,
                "method_id": candidate["method_id"],
                "candidate_digest": entry["record_digest"],
                "candidate_lifecycle": candidate["status"],
                **(
                    impedance_method_approval_facts(candidate)
                    if entry["record_digest"] == candidate["digest"]
                    else {
                        "empirical_validation": {name: "not_recorded" for name in PHYSICAL_VALIDATIONS},
                        "operational_acceptance_statement": (
                            "The approval line pins a different method record than the current one; "
                            "re-approve against the current record."
                        ),
                    }
                ),
            }
        try:
            candidate = load_active_phantom_impedance_policy()
        except PhantomImpedancePolicyError:
            return None
        editable = (
            "preflight_absolute_max", "postflight_absolute_max",
            "within_scan_max_to_median_ratio", "postflight_to_preflight_max_ratio",
        )
        approved_values = {name: float(candidate[name]) for name in editable}
        approved_values["rail_and_saturation_rule"] = candidate["rail_and_saturation_rule"]
        return {
            **common,
            "policy_id": candidate["policy_id"],
            "candidate_digest": entry["record_digest"],
            "scope": "EXPERIMENT 1 PHANTOM / WATERMELON ONLY",
            "units": candidate["units"],
            "approved_values": approved_values,
        }

    def approved_refresh_stabilization_duration(self) -> float | None:
        """Main's approved settling duration: the value of the current,
        Main-scoped, signed ``refresh_settling`` line, or ``None``.

        ``current_approval`` has already
        re-validated a ``headset_response_check`` line against the live
        headset-response-check projection, so its approved value is read
        directly. P6 (pre-freeze batch, inventory cluster 5) the old
        evidence-selection path for the retired empirical collector
        (Workflow 5) is deleted, and anything that is not a direct-approval
        source fails closed here, as defence in depth behind
        ``current_approval``, which already refuses it.
        """

        record = self.current_approval("refresh_settling")
        if not record:
            return None
        if record.get("source") in REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES:
            return float(record["approved_value_s"])
        return None

    def current_technical_validation_set(self) -> dict[str, Any] | None:
        """Return the Protocol-signed set only while every exact referenced
        component is current; any other stored set record is never current."""

        record = self.current_approval("technical_validation_set")
        if record is None:
            return None
        if record.get("source") == "protocol_signing_snapshot":
            latest_signature = self.latest_protocol_signature()
            if latest_signature is None or latest_signature.get("current") is not True:
                return None
            if self.protocol_snapshot_provider is None:
                return None
            projection = self.protocol_snapshot_provider()
            if (projection.get("signature_state") or {}).get("status") != "signed":
                return None
            references = record.get("selected_records") or {}
            if not references:
                return None
            for kind, approval_id in references.items():
                current = self.current_approval(str(kind))
                if current is None or current.get("approval_id") != approval_id:
                    return None
            return record
        # L1 (P5) a set record the Protocol signature did not write -- the
        # shape only the retired unsigned approve_technical_validation_set
        # wrote, which can still be on disk from before -- is never
        # current. Fail closed so Main stays blocked until the Protocol is
        # signed; the stored record is kept as history, never treated as current.
        return None

    def snapshot(self) -> dict[str, Any]:
        state = self.load()
        impedance = load_active_impedance_method_authority()
        phantom = load_active_phantom_impedance_policy()
        return {
            "schema_version": "experiment1_investigator_validation_projection.v1",
            "software_applicability_records": state["software_applicability"],
            "result_applicability_records": state["result_applicability"],
            "approval_history": state["approvals"],
            "protocol_signature_history": state.get("protocol_signatures", []),
            "current_approvals": {
                **{
                    kind: self.current_approval(kind)
                    for kind in (
                        "refresh_settling", "impedance_method", "phantom_contact_policy",
                    )
                },
                "technical_validation_set": self.current_technical_validation_set(),
            },
            "selected_evidence": self.selected_evidence(),
            "candidates": {
                "impedance_method": impedance,
                "phantom_contact_policy": phantom,
                "operational_qc_thresholds": [
                    {
                        "name": name,
                        "unit": unit,
                        "value": None,
                        "meaning": THRESHOLD_MEANINGS[name],
                    }
                    for name, unit in REQUIRED_THRESHOLDS.items()
                ],
            },
            "approved_refresh_stabilization_s": self.approved_refresh_stabilization_duration(),
        }


def approval_record_digest_refusal(kind: str, entry: Mapping[str, Any] | None) -> str | None:
    """AUD15-04: the plain-English refusal reason when an APPROVED
    ``impedance_measurement_method``/``phantom_contact_policy`` approval
    line's pinned ``config/study_config.yaml`` ``record_digest`` no longer
    matches its referenced record's own live ``digest`` -- ``None`` when the
    approval is unapproved (a different, already-handled refusal at the
    caller) or when the pinned and live digests still match.

    ``eeg/routes_pre_run.py``'s Gate 3 (``policy_check``) previously checked
    only ``entry["approved"]``, never this digest -- so a config approval
    line pinning a digest that no longer matches its referenced impedance-
    method-authority/phantom-impedance-policy record (edited after approval,
    or a stale/zeroed pin) still read as a policy PASS. ``kind`` is the
    config approval key (``eeg.routes_pre_run.policy_check``'s own
    ``approvals`` dict keys: ``"impedance_measurement_method"`` or
    ``"phantom_contact_policy"``); ``entry`` is
    ``config["approvals"][kind]`` as loaded by ``eeg.study_config.load``.

    This mirrors the Main gate's own ``candidate_digest``-vs-live-``digest``
    comparison (``MainExperimentAuthority._attempt_authority_snapshot``,
    ``eeg/acquisition/main_experiment.py``), and
    ``eeg.study_config.operational_qc_threshold_record_refusal``'s sibling
    shape for the QC-threshold record -- same failure class, same fix
    pattern, applied to the two approval kinds that pattern had not yet
    reached.

    Deliberately does NOT itself re-check the boolean approval field --
    the caller (``eeg.routes_pre_run.policy_check``) only calls this once
    it has already confirmed the approval is on record, in an ``elif``
    branch after its own "absent" check; re-checking it here would be a
    second, independent site spelling the same field-name literal
    (``tests/test_approvals_single_source.py``'s ratchet already pins
    ``eeg/investigator_validation.py`` at exactly one).
    """

    if not isinstance(entry, Mapping):
        return None
    pinned_digest = entry.get("record_digest")
    if kind == "impedance_measurement_method":
        label = "Impedance measurement method"
        try:
            candidate = load_active_impedance_method_authority()
        except ImpedanceMethodAuthorityError:
            return (
                f"{label} approval is on record, but its referenced "
                "authority record could not be loaded -- re-approve against "
                "the current record."
            )
    elif kind == "phantom_contact_policy":
        label = "Watermelon-phantom contact policy"
        try:
            candidate = load_active_phantom_impedance_policy()
        except PhantomImpedancePolicyError:
            return (
                f"{label} approval is on record, but its referenced policy "
                "record could not be loaded -- re-approve against the "
                "current record."
            )
    else:
        return None
    live_digest = candidate.get("digest")
    if not pinned_digest or live_digest != pinned_digest:
        return (
            f"{label} approval's pinned record digest does not match its "
            "referenced record -- the record changed since approval, or "
            "the pinned digest is invalid; re-approve against the current "
            "record."
        )
    return None


__all__ = [
    "InvestigatorValidationError", "InvestigatorValidationService", "SCHEMA_VERSION",
    "approval_record_digest_refusal",
]
