"""Server-owned Main Experiment slot authority and readiness boundary."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any, Mapping

from eeg.contracts.approval import APPROVED_STATUS
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.contracts.study_state import StudyStateError
from eeg.aliasing_sequence import ALIASING_REFRESH_STABILIZATION_S
from eeg.contracts.canonical_json import canonical_json_sha256, always_full_rehash, hash_each_file_once
from eeg.operational_qc.thresholds import (
    ThresholdAuthorityError,
    build_threshold_set,
)
from eeg.impedance_method_authority import (
    ImpedanceMethodAuthorityError,
    load_active_impedance_method_authority,
    validate_impedance_method_authority,
)
from eeg.phantom_impedance_policy import (
    PhantomImpedancePolicyError,
    load_active_phantom_impedance_policy,
    validate_phantom_impedance_policy,
)
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from eeg.technical_validation.refresh_settling import RESULT_SCHEMA as REFRESH_SETTLING_RESULT_SCHEMA
from eeg.protocol_signing import (
    STALE_PROTOCOL_MAIN_MESSAGE,
    TECHNICAL_VALIDATION_SET_MAIN_MESSAGE,
    UNSIGNED_PROTOCOL_MAIN_MESSAGE,
    live_signature_refusal,
    signature_main_refusal,
)
from eeg.acquisition.study_state import planned_vs_collected_text
from eeg.run_count import main_planned_run_count_refusal, main_slot_pool_count
from eeg.study_config import StudyConfigError
from eeg.study_config import fingerprint as compute_study_config_fingerprint
from eeg.study_config import load as load_study_config
from eeg.study_config import operational_qc_threshold_authority


_UNIT_TEXT = {"count": "", "seconds": " s", "hertz": " Hz", "ppm": " ppm"}
_COMPARISON_TEXT = {"le": "at most", "ge": "at least"}


def main_clock_timing_refusal_for(study_config_document: Mapping[str, Any]) -> str | None:
    """the refusal a Main attempt freeze gives when the quality-limits
    record named by the configuration does not carry the signed Main
    clock-timing values as given (``None`` when it does)."""

    from eeg.operational_qc.qc_record import REPO_ROOT as QC_REPO_ROOT
    from eeg.operational_qc.qc_record import main_clock_timing_limits_refusal

    qc = study_config_document.get("operational_qc_thresholds") or {}
    try:
        record_raw = json.loads(
            (QC_REPO_ROOT / str((qc.get("record") or {}).get("path") or "")).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        return f"The quality-limits record could not be read: {exc}."
    try:
        return main_clock_timing_limits_refusal(record_raw)
    except ValueError as exc:  # never raise out of status or the freeze
        return f"The signed Main clock-timing values could not be checked: {exc}."


def main_display_rate_limit_for(study_config_document: Mapping[str, Any]) -> tuple[float | None, str | None]:
    """Decision of 2026-11-29: the sixteenth quality limit (display-rate limit) of the
    quality-limits record the configuration names, as the signed record holds it --
    ``(value, None)``, or ``(None, plain-English refusal)`` when that record has none (made
    before the limit was kept in it) or it is invalid. Never raises."""

    from eeg.operational_qc.qc_record import REPO_ROOT as QC_REPO_ROOT
    from eeg.operational_qc.qc_record import display_rate_limit_from_config

    return display_rate_limit_from_config(study_config_document, repo_root=QC_REPO_ROOT)


def main_qc_limits_display(snapshot: Mapping[str, Any] | None) -> dict:
    """display only: the fifteen configured values (rows 1-15 of the sixteen quality limits) of a Main attempt's
    frozen threshold set, then the sixteenth when the set froze one from the signed record, in the fixed table order, each with a plain-English
    line that can be quoted word for word. Reads the frozen set; decides
    nothing."""

    if not snapshot:
        return {"status": "unavailable", "limits": [], "lines": []}
    from eeg.investigator_validation import THRESHOLD_MEANINGS
    from eeg.operational_qc.thresholds import THRESHOLD_TABLE

    frozen = snapshot["operational_qc_thresholds"]["thresholds"]
    limits, lines = [], []
    for key in THRESHOLD_TABLE:
        entry = frozen[key]
        limits.append({
            "key": key,
            "label": THRESHOLD_MEANINGS[key],
            "value": entry["value"],
            "unit": entry["unit"],
            "comparison": entry["comparison"],
        })
        lines.append(
            f"{THRESHOLD_MEANINGS[key]}: {_COMPARISON_TEXT[entry['comparison']]} "
            f"{entry['value']!r}{_UNIT_TEXT[entry['unit']]}"
        )
    from eeg.operational_qc.thresholds import DISPLAY_RATE_LIMIT_KEY

    signed_limit = frozen.get(DISPLAY_RATE_LIMIT_KEY)
    if isinstance(signed_limit, Mapping):
        # the sixteenth, frozen from the signed quality-limits record (decision of 2026-11-29)
        label = "Headset display rate departure from the declared rate (signed quality-limits record)"
        limits.append({
            "key": DISPLAY_RATE_LIMIT_KEY,
            "label": label,
            "value": signed_limit["value"],
            "unit": signed_limit["unit"],
            "comparison": signed_limit["comparison"],
        })
        lines.append(
            f"{label}: {_COMPARISON_TEXT[signed_limit['comparison']]} "
            f"{signed_limit['value']!r}{_UNIT_TEXT[signed_limit['unit']]}"
        )
    return {
        "status": "computed_as_frozen",
        "approved_refresh_stabilization_s": snapshot["approved_refresh_stabilization_s"],
        "limits": limits,
        "lines": lines,
    }


class MainExperimentAuthorityError(RuntimeError):
    def __init__(self, code: str, message: str, *, blockers: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.blockers = list(blockers or [])

    def to_dict(self) -> dict:
        return {
            "reason_code": self.code,
            "message": str(self),
            "blocking_reasons": self.blockers,
        }


class MainExperimentAuthority:
    """Resolve the current formal slot without accepting browser slot state."""

    def __init__(
        self,
        *,
        study_state,
        frozen_allocation,
        attempt_registry,
        allow_test_only_threshold_authority: bool = False,
        allow_test_only_phantom_policy: bool = False,
        allow_test_only_impedance_method: bool = False,
        isolated_test: bool = False,
        investigator_validation=None,
        boundary_base_dir=None,
    ) -> None:
        # durable boundary state base_dir; when given
        # ``status`` never offers "Accept Run and Advance" for an attempt
        # whose own post-scan failed. Optional/back-compatible.
        self.boundary_base_dir = boundary_base_dir
        self.study_state = study_state
        self.frozen_allocation = frozen_allocation
        self.attempt_registry = attempt_registry
        self.allow_test_only_threshold_authority = allow_test_only_threshold_authority
        self.allow_test_only_phantom_policy = allow_test_only_phantom_policy
        self.allow_test_only_impedance_method = allow_test_only_impedance_method
        self.isolated_test = isolated_test
        self.investigator_validation = investigator_validation

    def _own_boundary_scan_failure(self, attempt: Mapping[str, Any]) -> dict | None:
        """this attempt's own post-scan failed, or state unreadable (fail closed)."""

        if self.boundary_base_dir is None:
            return None
        from eeg.protocol_execution import boundary_contact, post_scan_not_valid

        run_id = str(attempt.get("run_id") or "")
        attempt_id = attempt.get("attempt_id")
        try:
            history = boundary_contact.find_block_history_for_run(
                self.boundary_base_dir,
                run_id=run_id,
                attempt_id=attempt_id,
                scientific_purpose="MAIN_EXPERIMENT",
            )
        except boundary_contact.BoundaryContactStateError as exc:
            return {
                "run_id": run_id,
                "attempt_id": attempt_id,
                "reason_code": "boundary_state_unreadable",
                "reason": str(exc),
                "next_action": "restore_boundary_contact_state",
                "reversal_pair": None,
            }
        if history is None:
            return None
        return {
            "run_id": run_id,
            "attempt_id": attempt_id,
            "reason_code": "own_boundary_scan_failed_repeat_pair",
            "next_action": "repeat_both_runs_of_reversal_pair",
            "reversal_pair": history.get("reversal_pair"),
            # The block's kind (``post_scan_not_valid`` for a not-valid end-of-Run
            # contact check, None for a real contact failure) and the odd Run the pair
            # is recorded again from, so the panel text can branch on it.
            **post_scan_not_valid.block_kind_fields(history),
        }

    @hash_each_file_once()  # pm622: one authority read hashes each accepted raw file at most once
    def status(
        self, *, eeg_source: str, quest_source: str,
        live_identity: Mapping[str, Any] | None = None,
    ) -> dict:
        study = self.study_state.status()
        refs = study.get("record_refs") or {}
        planned = self._planned_run_count(study)
        slot_number = self.attempt_registry.recommended_main_experiment_slot()
        accepted = self.attempt_registry.accepted_main_experiment_slots()
        slot = self.frozen_allocation.slot(slot_number) if slot_number else None
        unresolved = (
            self.attempt_registry.unresolved_main_experiment_attempt(slot_number)
            if slot_number else None
        )
        attempts = (
            self.attempt_registry.main_experiment_attempts(slot_number)
            if slot_number else []
        )
        latest_attempt = sorted(
            attempts,
            key=lambda item: int(item.get("run_attempt_number") or 0),
        )[-1] if attempts else None
        production_root = Path(self.attempt_registry.data_root).resolve(strict=False)
        blockers: list[str] = []
        # Gate 6's own threshold-authority read is now config-only --
        # config/study_config.yaml's operational_qc_thresholds block, via
        # eeg.study_config.operational_qc_threshold_authority -- with no
        # fallback to the legacy investigator-validation/record_refs path
        # this replaces. That legacy path (InvestigatorValidationService
        # .current_approval("operational_qc_policy"), refs.get(
        # "operational_qc_threshold_authority"), and
        # validate_operational_threshold_authority) is UNCHANGED and stays
        # live for _attempt_authority_snapshot below -- a separate
        # mechanism (the exact-authority freeze taken when a Main attempt
        # is actually reserved), out of this item's scope.
        # note that this exact migration was blocked on a category-1
        # QC-policy decision, now supplied by the rule above.
        try:
            study_config_document = load_study_config()
        except StudyConfigError:
            study_config_document = None
        threshold_authority = (
            operational_qc_threshold_authority(
                study_config_document, eeg_source=eeg_source,
                live_identity=live_identity,
            )
            if study_config_document is not None else None
        )
        # stage 1 (docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md
        # map row 5 / §h stage 1) Gate 3 no longer needs this repo-record
        # fallback -- it reads config/study_config.yaml directly via
        # eeg.study_config.load. The frozen study-state record_refs remain
        # the only source here; there is no repo-record fallback any more.
        phantom_policy = refs.get("phantom_contact_impedance_policy")
        phantom_policy_state = (
            str(phantom_policy.get("status") or "absent")
            if isinstance(phantom_policy, dict) else "absent"
        )
        try:
            approved_phantom_policy = validate_phantom_impedance_policy(
                phantom_policy,
                require_approved=True,
                allow_test_only=self.allow_test_only_phantom_policy,
                isolated_test=self.isolated_test,
            )
        except PhantomImpedancePolicyError:
            approved_phantom_policy = None
        # stage 1 (map row 4 / §h stage 1) same disposition as the
        # phantom-policy fallback above -- Gate 3 reads config/study_config.yaml
        # directly; the frozen study-state record_ref is the only source here.
        impedance_method = refs.get("impedance_measurement_method")
        impedance_method_state = (
            str(impedance_method.get("status") or "absent")
            if isinstance(impedance_method, dict) else "absent"
        )
        try:
            approved_impedance_method = validate_impedance_method_authority(
                impedance_method,
                require_approved=True,
                allow_test_only=self.allow_test_only_impedance_method,
                isolated_test=self.isolated_test,
            )
        except ImpedanceMethodAuthorityError:
            approved_impedance_method = None

        technical_set = (
            self.investigator_validation.current_technical_validation_set()
            if self.investigator_validation is not None else None
        )
        method_approval = (
            self.investigator_validation.current_approval("impedance_method")
            if self.investigator_validation is not None else None
        )
        phantom_approval = (
            self.investigator_validation.current_approval("phantom_contact_policy")
            if self.investigator_validation is not None else None
        )
        settling_approval = (
            self.investigator_validation.current_approval("refresh_settling")
            if self.investigator_validation is not None else None
        )
        if (
            self.investigator_validation is not None
            and self.investigator_validation.approved_refresh_stabilization_duration() is None
        ):
            settling_approval = None

        # follow-up, tightened by
        # (confirmed by the
        # operator) the Main gate requires a CURRENT, Main-scoped
        # protocol signature, not merely the absence of an emulator-scoped
        # one. Before this fix, ``signature_main_refusal`` was only reached
        # when a *current* signature already existed -- no signature at all,
        # or a signature that had gone stale (superseded/invalidated), added
        # no blocker here at all, silently relying on other, unrelated
        # blockers (technical-validation set, refresh settling...) to keep
        # Main closed. Those overlap heavily but are not the same fact, and
        # nothing previously asserted the positive requirement t
        # names. All three cases -- unsigned, stale, emulator/legacy-scoped
        # -- are refused explicitly, in that order, below.
        if self.investigator_validation is not None:
            latest_signature = self.investigator_validation.latest_protocol_signature()
            if latest_signature is None:
                blockers.append(UNSIGNED_PROTOCOL_MAIN_MESSAGE)
            elif (
                latest_signature.get("current") is not True
                # Dead-ends fix: currency is checked live, not only
                # from the stored flag (a drift is no longer written into it).
                # (EEG MINOR-1) Main refuses when no live check is wired.
                or live_signature_refusal(
                    self.investigator_validation, latest_signature, require_live=True
                ) is not None
            ):
                blockers.append(STALE_PROTOCOL_MAIN_MESSAGE)
            else:
                signed_content = (latest_signature.get("snapshot") or {}).get("content")
                refusal = signature_main_refusal(signed_content)
                if refusal:
                    blockers.append(refusal)
                # pm154: the preregistration text is a reference, not part of the
                # build; its digest (recorded by the signature) is never judged here.

        if technical_set is None and (
            self.investigator_validation is not None
            or not refs.get("technical_validation_approval_record")
        ):
            blockers.append(TECHNICAL_VALIDATION_SET_MAIN_MESSAGE)
        if threshold_authority is None:
            blockers.append("Approved operational QC thresholds are absent")
        else:
            # (point 4) the freeze's own refusal, shown early.
            clock_refusal = main_clock_timing_refusal_for(study_config_document)
            if clock_refusal is not None:
                blockers.append(clock_refusal)
            # decision of 2026-11-29: the freeze's display-rate-limit refusal, shown early.
            _limit, limit_refusal = main_display_rate_limit_for(study_config_document)
            if limit_refusal is not None:
                blockers.append(limit_refusal)
        if approved_phantom_policy is None and phantom_approval is None:
            blockers.append("Approved watermelon-phantom contact policy is absent")
        if approved_impedance_method is None and method_approval is None:
            blockers.append("Approved impedance measurement method is absent")
        if self.investigator_validation is not None and settling_approval is None:
            blockers.append("Approved refresh settling duration is absent")
        if not refs.get("freeze_record_digest"):
            blockers.append("Preregistration freeze is absent")
        # PM pm162: after the first Main booking the configured Main planned Run
        # count must still equal the recorded one.
        if study_config_document is not None:
            planned_refusal = main_planned_run_count_refusal(study, config=study_config_document)
            if planned_refusal is not None:
                blockers.append(planned_refusal["reason"])
        if study["study_phase"] not in {"preregistration_frozen", "collection_active"}:
            blockers.append("Main collection phase has not started")
        if str(eeg_source) != "hardware":
            blockers.append("Real EEG hardware is required")
        if str(quest_source) != "hardware":
            blockers.append("Real Quest hardware is required")
        if production_root.name.lower() != "data":
            blockers.append("Production data root is unavailable")
        if unresolved is not None:
            blockers.append("Current slot has an unresolved attempt")
        if slot_number is None:
            blockers.append("Collection is already complete")

        # display only (point 1) the fifteen configured values (rows 1-15 of the sixteen quality limits)
        # a Main attempt freezes, computed by the freeze itself -- never a gate here.
        frozen_preview = None
        if threshold_authority is not None and settling_approval is not None:
            try:
                frozen_preview = self._attempt_authority_snapshot(
                    eeg_source=eeg_source, live_identity=live_identity,
                )
            except MainExperimentAuthorityError:
                frozen_preview = None

        formal_status = (
            self.attempt_registry.formal_slot_status(slot_number)
            if slot_number else "Accepted"
        )
        actions: list[str] = []
        if not blockers and slot_number:
            actions.append(
                "Retry Current Slot"
                if formal_status == "QC failed — retry required"
                else "Start Current Slot"
            )
        if latest_attempt and str(latest_attempt.get("status")) in {
            "QC_FAILED", "QC_BLOCKED_PENDING_THRESHOLDS", "QC_PASSED", "QC_NOT_EVALUABLE"
        }:
            actions.append("Review QC")
        own_boundary_scan_failed = None
        if unresolved and str(unresolved.get("status")) == "QC_PASSED":
            own_boundary_scan_failed = self._own_boundary_scan_failure(unresolved)
            if own_boundary_scan_failed is None:
                actions.append("Accept Run and Advance")

        return {
            "schema_version": "main_experiment_authority_status.v1",
            "title": "MAIN EXPERIMENT",
            "status": "blocked" if blockers else "ready",
            "study_phase": study["study_phase"],
            "current_slot": slot_number,
            "accepted_runs": len(accepted),
            # PM pm162: the Main planned Run count (recorded at the first booking, configured
            # before it, 24 by default); completion is accepted == planned.
            "required_runs": planned,
            "planned_run_count": planned,
            "accepted_run_count": len(accepted),
            "planned_vs_collected": planned_vs_collected_text(planned, len(accepted)),
            "collection_lock": study["collection_lock"],
            "analysis_lock": study["analysis_lock"],
            "sequence_length": len(slot["flat_sequence"]) if slot else None,
            "sequence_authority": "verified" if slot and self._pair_verified(slot) else "unavailable",
            "sequence_digest": slot.get("sequence_digest") if slot else None,
            "current_allocation": dict(slot) if slot else None,
            "reversal_pair": ((int(slot_number) + 1) // 2) if slot_number else None,
            "parity": ("odd" if int(slot_number) % 2 else "even") if slot_number else None,
            "expected_next_partner": (
                int(slot_number) + 1 if slot_number and int(slot_number) % 2 else None
            ),
            "current_attempt": unresolved or latest_attempt,
            "formal_slot_status": formal_status,
            "available_actions": actions,
            # Server-side field the front end can use: non-null
            # means "do not offer acceptance; repeat both Runs of the pair".
            "own_boundary_scan_failed": own_boundary_scan_failed,
            "blocking_reasons": blockers,
            "start_allowed": not blockers,
            "threshold_authority": (
                {
                    "source": threshold_authority["source"],
                    "record": threshold_authority["record"],
                }
                if threshold_authority is not None
                else "absent"
            ),
            "main_qc_limits": main_qc_limits_display(frozen_preview),
            "refresh_stabilization": (
                {
                    "status": "approved",
                    "approval_id": settling_approval["approval_id"],
                    "approved_value_s": settling_approval["approved_value_s"],
                }
                if settling_approval is not None
                else {
                    "status": "missing",
                    "default_candidate_s": float(ALIASING_REFRESH_STABILIZATION_S),
                }
            ),
            "technical_validation_set": (
                {
                    "status": "approved",
                    "approval_id": technical_set["approval_id"],
                    "selected_records": technical_set["selected_records"],
                }
                if technical_set is not None
                else {"status": "missing"}
            ),
            "phantom_contact_policy": (
                {
                    "policy_id": approved_phantom_policy["policy_id"],
                    "digest": approved_phantom_policy["digest"],
                    "status": approved_phantom_policy["status"],
                    "operator_summary": (
                        "Every channel must be 500 kOhm or lower; no channel may exceed "
                        "3x the current median or more than double after the Run; railing "
                        "or saturation fails the check."
                    ),
                }
                if approved_phantom_policy is not None
                else {
                    "policy_id": phantom_approval["policy_id"],
                    "status": "approved",
                    "approval_id": phantom_approval["approval_id"],
                    "production_eligible": True,
                    "empirical_candidate_unchanged": True,
                    "approved_values": phantom_approval["approved_values"],
                }
                if phantom_approval is not None
                else {"status": phantom_policy_state, "production_eligible": False}
            ),
            "impedance_measurement_method": (
                {
                    "method_id": approved_impedance_method["method_id"],
                    "digest": approved_impedance_method["digest"],
                    "status": approved_impedance_method["status"],
                    "approval_basis": approved_impedance_method.get("approval_basis"),
                    "production_eligible": not bool(approved_impedance_method.get("test_only")),
                }
                if approved_impedance_method is not None
                else {
                    "method_id": method_approval["method_id"],
                    # D2: "approved" with the basis and the statement the approval
                    # carries from the record, never "approved_for_study"/candidate.
                    "status": APPROVED_STATUS,
                    "approval_basis": method_approval.get("approval_basis"),
                    "approval_statement": method_approval.get("operational_acceptance_statement"),
                    "approval_id": method_approval["approval_id"],
                    # A record without the key means "not recorded", never validated.
                    "empirical_validation": method_approval.get("empirical_validation")
                    or {
                        name: "not_recorded"
                        for name in (
                            "passive_fixture_validation",
                            "pinned_gui_comparison",
                            "watermelon_confirmation",
                        )
                    },
                    "production_eligible": True,
                }
                if method_approval is not None
                else {"status": impedance_method_state, "production_eligible": False}
            ),
        }

    @always_full_rehash
    def prepare_start(
        self, *, eeg_source: str, quest_source: str,
        live_identity: Mapping[str, Any] | None = None,
    ) -> dict:
        status = self.status(
            eeg_source=eeg_source, quest_source=quest_source,
            live_identity=live_identity,
        )
        if status["blocking_reasons"]:
            raise MainExperimentAuthorityError(
                "main_experiment_start_blocked",
                "The current Main Experiment slot cannot be started",
                blockers=status["blocking_reasons"],
            )
        try:
            self.study_state.assert_acquisition_allowed(
                AcquisitionPurpose.MAIN_EXPERIMENT
            )
        except StudyStateError as exc:
            raise MainExperimentAuthorityError(
                exc.code, str(exc), blockers=[str(exc)]
            ) from exc
        run_number = int(status["current_slot"])
        allocation = self.frozen_allocation.execution_snapshot(
            run_number, AcquisitionPurpose.MAIN_EXPERIMENT
        )
        if not self._pair_verified(allocation):
            raise MainExperimentAuthorityError(
                "main_experiment_frozen_sequence_invalid",
                "Frozen sequence or odd/even reversal authority failed verification",
            )
        result = {
            "schema_version": "main_experiment_start_authority.v1",
            "purpose": "MAIN_EXPERIMENT",
            "run_number": run_number,
            "allocation": allocation,
            "sequence": list(allocation["flat_sequence"]),
            "sequence_length": len(allocation["flat_sequence"]),
            "sequence_authority": "verified",
        }
        frozen = self._attempt_authority_snapshot(
            eeg_source=eeg_source, live_identity=live_identity,
        )
        if frozen is not None:
            result["operational_authorities"] = frozen
        return result

    @hash_each_file_once()
    def provisional_status(
        self, *, eeg_source: str, quest_source: str,
        live_identity: Mapping[str, Any] | None = None,
    ) -> dict:
        """Project physical acquisition separately from formal acceptance."""

        result = self.status(
            eeg_source=eeg_source, quest_source=quest_source,
            live_identity=live_identity,
        )
        projection = self.attempt_registry.provisional_acquisition_projection()
        acquisition_slot = projection["acquisition_cursor_slot"]
        acceptance_slot = projection["acceptance_cursor_slot"]
        accepted_count = len(self.attempt_registry.accepted_main_experiment_slots())
        blockers = [
            reason
            for reason in result.get("blocking_reasons") or []
            if reason
            not in {
                "Current slot has an unresolved attempt",
                "Collection is already complete",
            }
        ]
        current_attempt = None
        current_allocation = None
        if acquisition_slot is not None:
            current_allocation = self.frozen_allocation.slot(acquisition_slot)
            current_attempt = self.attempt_registry.unresolved_main_experiment_attempt(
                acquisition_slot
            )
            if projection["active_or_uncertain_attempt_keys"]:
                blockers.append("Current provisional acquisition slot has an unresolved attempt")

        start_allowed = acquisition_slot is not None and not blockers
        result.update(projection)
        result.update(
            schema_version="main_experiment_provisional_authority_status.v1",
            status="ready" if start_allowed else "blocked",
            current_slot=acquisition_slot,
            acquisition_cursor_slot=acquisition_slot,
            acceptance_cursor_slot=acceptance_slot,
            accepted_runs=accepted_count,
            current_allocation=(
                dict(current_allocation) if current_allocation is not None else None
            ),
            current_attempt=current_attempt,
            blocking_reasons=blockers,
            start_allowed=start_allowed,
            acquired_pending_sd_count=projection["pending_sd_count"],
        )
        return result

    @always_full_rehash
    def prepare_provisional_start(
        self,
        run_number: int,
        *,
        eeg_source: str,
        quest_source: str,
        live_identity: Mapping[str, Any] | None = None,
    ) -> dict:
        """Freeze authority for the exact server-derived acquisition cursor."""

        status = self.provisional_status(
            eeg_source=eeg_source,
            quest_source=quest_source,
            live_identity=live_identity,
        )
        requested = int(run_number)
        if status["blocking_reasons"] or not status["start_allowed"]:
            raise MainExperimentAuthorityError(
                "main_experiment_provisional_start_blocked",
                "The requested provisional Main acquisition slot cannot be started",
                blockers=status["blocking_reasons"],
            )
        if requested != int(status["acquisition_cursor_slot"]):
            raise MainExperimentAuthorityError(
                "main_experiment_provisional_slot_mismatch",
                "The requested slot is not the server-derived provisional acquisition cursor",
            )
        try:
            self.study_state.assert_acquisition_allowed(AcquisitionPurpose.MAIN_EXPERIMENT)
        except StudyStateError as exc:
            raise MainExperimentAuthorityError(
                exc.code,
                str(exc),
                blockers=[str(exc)],
            ) from exc
        allocation = self.frozen_allocation.execution_snapshot(
            requested,
            AcquisitionPurpose.MAIN_EXPERIMENT,
        )
        if not self._pair_verified(allocation):
            raise MainExperimentAuthorityError(
                "main_experiment_frozen_sequence_invalid",
                "Frozen sequence or odd/even reversal authority failed verification",
            )
        result = {
            "schema_version": "main_experiment_provisional_start_authority.v1",
            "authority_mode": "provisional_acquisition",
            "purpose": "MAIN_EXPERIMENT",
            "run_number": requested,
            "allocation": allocation,
            "sequence": list(allocation["flat_sequence"]),
            "sequence_length": len(allocation["flat_sequence"]),
            "sequence_authority": "verified",
            "acquisition_cursor_slot": status["acquisition_cursor_slot"],
            "acceptance_cursor_slot": status["acceptance_cursor_slot"],
        }
        frozen = self._attempt_authority_snapshot(
            eeg_source=eeg_source, live_identity=live_identity,
        )
        if frozen is not None:
            result["operational_authorities"] = frozen
        return result

    def _attempt_authority_snapshot(
        self, *, eeg_source: str | None = None,
        live_identity: Mapping[str, Any] | None = None,
    ) -> dict | None:
        """Freeze the exact investigator authorities used to admit one attempt.

        ** (Opus):**
        ``eeg_source``/``live_identity`` are now threaded into this
        method's own ``operational_qc_threshold_authority`` read below,
        matching Gate 3 (``eeg.routes_pre_run.policy_check``) and Gate 6
        (``status`` above) -- previously this call passed neither, so the
        emulator/hardware ``source`` mismatch refusal (and, before this same
the device-identity comparison) fired at the two
        readiness gates but not here, at the point a Main attempt is
        actually frozen and reserved. The gap was narrow even before this
        fix -- the record's own content validation
        (:func:`eeg.operational_qc.qc_record.validate_qc_threshold_record`)
        still ran unconditionally and caught a genuinely malformed record
        regardless of ``eeg_source`` -- but a record that had already
        cleared Gate 3/Gate 6 by relabelling its declared ``source`` could
        reach this freeze point without the same category check being
        re-applied. Both callers (``prepare_start``, above, and
        ``prepare_provisional_start``) already have ``eeg_source`` in scope
        and now pass it through.

        stage 2 (operator recorded
        category-1 decision resolving the scope note) the
        operational-QC threshold set is now built straight from
        ``config/study_config.yaml``'s ``thresholds`` block plus
        :func:`eeg.operational_qc.thresholds.build_threshold_set`'s own
        fixed constant direction/unit table -- exactly like
        ``config_fingerprint`` below, both read from the same
        ``eeg.study_config.load``/``fingerprint`` call at the moment
        this snapshot is frozen. There is no longer a separate
        ``operational_qc_policy`` investigator-approval record to read or
        cross-check: the old generic table-driven authority document (an
        arbitrary investigator-supplied ``{value, unit, comparison}`` triple
        per key, its direction inferred from the key's own name at approval
        time) is gone, along with the ``InvestigatorValidationService``
        writer that produced it (``approve_operational_qc`` -- see
        ``eeg/investigator_validation.py``'s disposition note). The human
        researcher's sign-off for this threshold set is the signed
        quality-limits line the Protocol signature writes
        (``operational_qc_policy``, pinned to the limits record's path and
        digest; D1 variant a) plus Gate 6's own
        ``source: technical_validation`` + record-fingerprint requirement
        (``eeg.study_config.operational_qc_threshold_authority``), both
        checked below before this method will build a threshold set at all.

        The impedance-method and phantom-policy halves of this snapshot are
        UNCHANGED -- still the exact legacy investigator-validation
        authority freeze (a different, unmigrated mechanism; the
        exact-authority freeze taken when a Main attempt is actually
        reserved, not the readiness-gate display Gate 6/Gate 3 use). A
        config file that is missing, fails validation, or has no authorised
        hardware threshold set on record at freeze time fails this method
        closed, the same way an incomplete or mismatched investigator
        authority already does above -- this is an addition to the existing
        snapshot machinery, not a bypass of it.
        """

        service = self.investigator_validation
        if service is None:
            return None
        method_approval = service.current_approval("impedance_method")
        phantom_approval = service.current_approval("phantom_contact_policy")
        settling_approval = service.current_approval("refresh_settling")
        technical_set = service.current_technical_validation_set()
        approved_duration = service.approved_refresh_stabilization_duration()
        records = {
            "impedance_method_approval": method_approval,
            "phantom_contact_policy_approval": phantom_approval,
            "refresh_settling_approval": settling_approval,
            "technical_validation_set": technical_set,
        }
        if any(value is None for value in records.values()) or approved_duration is None:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_incomplete",
                "Exact current investigator authorities could not be frozen for this Main attempt",
            )
        try:
            method = validate_impedance_method_authority(
                load_active_impedance_method_authority(),
                allow_test_only=self.allow_test_only_impedance_method,
                isolated_test=self.isolated_test,
            )
            phantom = validate_phantom_impedance_policy(
                load_active_phantom_impedance_policy(),
                allow_test_only=self.allow_test_only_phantom_policy,
                isolated_test=self.isolated_test,
            )
        except (
            ImpedanceMethodAuthorityError,
            PhantomImpedancePolicyError,
        ) as exc:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_invalid",
                "Exact current investigator authorities could not be validated",
                blockers=[str(exc)],
            ) from exc
        if (
            method_approval.get("method_id") != method.get("method_id")
            or method_approval.get("candidate_digest") != method.get("digest")
            or phantom_approval.get("policy_id") != phantom.get("policy_id")
            or phantom_approval.get("candidate_digest") != phantom.get("digest")
        ):
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_mismatch",
                "Current investigator approvals do not match their exact candidate authorities",
            )
        try:
            study_config_document = load_study_config()
            config_fingerprint = compute_study_config_fingerprint()
        except StudyConfigError as exc:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_config_unavailable",
                "Study configuration could not be fingerprinted for this Main attempt",
                blockers=[str(exc)],
            ) from exc
        if operational_qc_threshold_authority(
            study_config_document, eeg_source=eeg_source, live_identity=live_identity,
        ) is None:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_thresholds_unavailable",
                "Approved operational QC thresholds could not be frozen for this Main attempt",
            )
        # D1 (variant a): the approval of this threshold set is the SIGNED
        # quality-limits line the Protocol signature writes (kind
        # ``operational_qc_policy``, eeg/investigator_validation.py
        # ``approve_protocol_snapshot``), not the config file's
        # approvals.operational_qc_thresholds line, which no page can write and
        # which is no longer read here. The line must pin a record (an
        # emulator-scoped signature records none) and it must be the exact
        # record this configuration names, path and digest. The live record
        # check above (operational_qc_threshold_authority) is unchanged; only
        # who approves changes.
        quality_line = service.current_approval("operational_qc_policy")
        if (
            not isinstance(quality_line, Mapping)
            or quality_line.get("not_recorded")
            or not quality_line.get("source_record_id")
            or not quality_line.get("source_record_digest")
        ):
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_thresholds_unapproved",
                "Operational QC thresholds are not approved for this Main attempt: "
                "sign the protocol to approve the quality limits",
            )
        limits_record = study_config_document["operational_qc_thresholds"].get("record") or {}
        if (
            quality_line.get("source_record_id") != limits_record.get("path")
            or quality_line.get("source_record_digest") != limits_record.get("digest")
        ):
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_thresholds_signature_mismatch",
                "The signed quality limits are not the limits record on file: "
                "sign the protocol again",
            )
        qc = study_config_document["operational_qc_thresholds"]
        # (operator) Main
        # freezes only a record whose five clock-timing limits are the signed
        # values as given (fail-closed), and its seven VR-timing limits
        # equal the limits this Main Run enforces on itself -- the Main
        # boundary policy at the approved settling frozen just above, filled
        # here because that value exists only once the settling is approved.
        from eeg.operational_qc.qc_record import main_boundary_thresholds

        d93_refusal = main_clock_timing_refusal_for(study_config_document)
        if d93_refusal is not None:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_clock_limits_not_d93",
                "Main's clock-timing limits are not the signed values",
                blockers=[d93_refusal],
            )
        # decision of 2026-11-29: the sixteenth quality limit is the signed record's own value,
        # frozen with the other fifteen; a record made before carries none and is refused here.
        display_rate_limit, limit_refusal = main_display_rate_limit_for(study_config_document)
        if limit_refusal is not None:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_display_rate_limit_absent",
                "The display-rate limit is not in the signed quality-limits record",
                blockers=[limit_refusal],
            )
        main_thresholds = {
            **dict(qc["thresholds"]),
            **main_boundary_thresholds(float(approved_duration)),
        }
        try:
            threshold = build_threshold_set(
                main_thresholds,
                source="hardware",
                config_fingerprint=config_fingerprint,
                record=qc.get("record"),
                display_rate_limit_hz=display_rate_limit,
            )
        except ThresholdAuthorityError as exc:
            raise MainExperimentAuthorityError(
                "main_experiment_authority_snapshot_invalid",
                "Exact current operational QC thresholds could not be validated",
                blockers=[str(exc)],
            ) from exc
        snapshot = {
            "schema_version": "main_attempt_operational_authorities.v3",
            "operational_qc_thresholds": deepcopy(threshold),
            "impedance_method_approval": deepcopy(method_approval),
            "impedance_measurement_method": deepcopy(method),
            "phantom_contact_policy_approval": deepcopy(phantom_approval),
            "phantom_contact_policy": deepcopy(phantom),
            "refresh_settling_approval": deepcopy(settling_approval),
            "approved_refresh_stabilization_s": float(approved_duration),
            "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
            "refresh_settling_result_schema": REFRESH_SETTLING_RESULT_SCHEMA,
            "technical_validation_set": deepcopy(technical_set),
            "config_fingerprint": config_fingerprint,
        }
        snapshot["authority_set_digest"] = canonical_json_sha256(snapshot)
        return snapshot

    def _planned_run_count(self, study: Mapping[str, Any] | None = None) -> int:
        """The Main planned Run count (PM pm162): the study-state status's, else the attempt
        registry's (which falls back to the slot pool, 24, when nothing is readable)."""

        planned = (study or {}).get("planned_run_count")
        if isinstance(planned, int) and not isinstance(planned, bool):
            return planned
        reader = getattr(self.attempt_registry, "planned_main_run_count", None)
        return int(reader()) if callable(reader) else main_slot_pool_count()

    def formal_slots(self) -> list[dict]:
        current = self.attempt_registry.recommended_main_experiment_slot()
        accepted = set(self.attempt_registry.accepted_main_experiment_slots())
        slots = []
        # PM pm162: the planned prefix of the allocation (slots 1..N, pairs 1..N/2).
        for entry in self.frozen_allocation.list_slots(self._planned_run_count(self.study_state.status())):
            number = int(entry["run_number"])
            slot_id = str(entry["run_slot_id"])
            slots.append({
                "run_number": number,
                "run_slot_id": slot_id,
                "reversal_pair": (number + 1) // 2,
                "parity": "odd" if number % 2 else "even",
                "sequence_digest": entry["sequence_digest"],
                "sequence_length": len(entry["flat_sequence"]),
                "sequence_authority": "verified" if self._pair_verified(entry) else "invalid",
                "status": (
                    "Accepted" if slot_id in accepted
                    else self.attempt_registry.formal_slot_status(number)
                    if number == current
                    else "Pending"
                ),
                "main_experiment_attempts": self.attempt_registry.main_experiment_attempts(number),
            })
        return slots

    def _pair_verified(self, slot: dict) -> bool:
        number = int(slot["run_number"])
        sequence = list(slot.get("flat_sequence") or [])
        if len(sequence) != 96 or sorted(sequence).count(72) != 24:
            return False
        if any(sequence.count(rate) != 24 for rate in (72, 80, 90, 120)):
            return False
        if number % 2:
            return (
                slot.get("reversal_role") == "odd_primary"
                and slot.get("reversal_source_run_slot_id") is None
            )
        prior = self.frozen_allocation.slot(number - 1)
        return (
            slot.get("reversal_role") == "even_session_reversal"
            and slot.get("reversal_source_run_slot_id") == prior["run_slot_id"]
            and sequence == list(reversed(prior["flat_sequence"]))
        )


__all__ = ["MainExperimentAuthority", "MainExperimentAuthorityError"]
