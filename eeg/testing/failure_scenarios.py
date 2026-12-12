"""Executable fail-closed regression scenarios for the Diagnostics page.

Every public scenario is bound to a fixed repository test which injects the
named fault at its owning production boundary.  This module deliberately does
not accept test paths from the browser.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable

from eeg.contracts.canonical_json import canonical_json_sha256


FAILURE_SCENARIO_POLICY_ID = "experiment1.synthetic_failure_scenarios.v2"
FAILURE_SCENARIO_EXECUTION_AUTHORITY = "isolated_pytest_regression.v1"


# The selectors are implementation authority, not browser input.  Several
# production-boundary tests intentionally cover a pair of closely related
# faults (for example missing Run boundaries and threshold exceedances).
FAILURE_SCENARIO_TEST_SELECTORS = {
    "wireless_packet_loss": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[packet-gap]",
    "sd_row_loss": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[sd-row-gap]",
    "sd_epoch_2499_samples": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[sd-2499]",
    "missing_run_start": "tests/test_phase7a2_selection.py::test_missing_and_reversed_boundaries_remain_explicit",
    "missing_run_end": "tests/test_phase7a2_selection.py::test_missing_and_reversed_boundaries_remain_explicit",
    "corrupt_semantic_frame": "tests/test_semantic_marker_codec.py::test_invalid_checksum_is_reported",
    "conflicting_semantic_frame": "tests/test_semantic_marker_codec.py::test_same_event_id_with_different_valid_payload_is_hard_conflict",
    "ambiguous_sd_match": "tests/test_pipeline_sd_dropzone.py::test_ambiguous_phase7a1_signature_remains_unattached",
    "wrong_run_signature": "tests/test_run_signature_matching.py::test_corrupt_run_start_signature_fails_safely",
    "excessive_affine_residual": "tests/test_main_run_operational_qc.py::test_approved_test_fixture_exercises_pass_and_threshold_failures_only_in_isolation",
    "excessive_clock_drift": "tests/test_main_run_operational_qc.py::test_approved_test_fixture_exercises_pass_and_threshold_failures_only_in_isolation",
    "railed_channel": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[rail]",
    "nonfinite_channel": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[nonfinite]",
    "refresh_verification_failure": "tests/test_quest_refresh_phase6b.py::test_ambiguous_real_active_mode_is_inconclusive_not_verified",
    "retained_interval_refresh_departure": "tests/test_quest_refresh_phase6b.py::test_post_epoch_audit_invalidates_changed_synthetic_physical_state",
    "screenshot_failure": "tests/test_main_run_operational_qc.py::test_each_hard_invariant_failure_wins_over_missing_thresholds[missing-screenshot]",
    "writer_queue_saturation": "tests/test_phase7a1_recording_integrity.py::test_queue_saturation_fails_without_silent_success",
    "failure_during_immutable_publication": "tests/test_phase7a1_sealing_lifecycle.py::test_failed_sd_staging_is_not_exposed_and_lifecycle_is_unchanged",
    "failure_after_publication_before_registry": "tests/test_phase7a1_sealing_lifecycle.py::test_retry_recovers_revision_published_before_catalog_failure",
    "failed_odd_slot": "tests/test_experiment1_study_state_v09.py::test_first_main_reservation_locks_root_and_same_slot_retries",
    "failed_even_slot": "tests/test_experiment1_study_state_v09.py::test_collection_lock_is_root_scoped_and_even_slot_must_retry",
    "application_restart": "tests/test_testing_campaign.py::test_campaign_pauses_after_run_and_resumes_after_service_restart",
    "corrupt_prior_extraction": "tests/test_wave2_research_provenance.py::test_ordinary_extraction_regenerates_same_explicit_source_without_legacy_writes",
    "corrupt_prior_analysis": "tests/test_wave2_research_provenance.py::test_ordinary_analysis_executions_are_append_like_and_unsealed",
    "corrupt_prior_report": "tests/test_wave3a_reporting_provenance.py::test_ordinary_reports_are_new_simple_publications",
}


@dataclass(frozen=True)
class FailureScenario:
    scenario_id: str
    title: str
    injection_stage: str
    detector_contract: str
    disposition: str
    retry_same_slot: bool
    publication_action: str
    operator_message: str


def _scenario(
    scenario_id: str,
    title: str,
    stage: str,
    detector: str,
    disposition: str = "fail_closed_preserve_evidence",
    retry_same_slot: bool = True,
    publication_action: str = "none",
    message: str | None = None,
) -> FailureScenario:
    return FailureScenario(
        scenario_id,
        title,
        stage,
        detector,
        disposition,
        retry_same_slot,
        publication_action,
        message or f"{title} was detected; evidence is preserved and the slot does not advance.",
    )


FAILURE_SCENARIOS = (
    _scenario("wireless_packet_loss", "Wireless packet loss", "acquisition", "wireless_continuity_qc.v1"),
    _scenario("sd_row_loss", "SD row loss", "sd_ingest", "sd_row_continuity_qc.v1"),
    _scenario("sd_epoch_2499_samples", "One 2,499-sample SD epoch", "run_extraction", "epoch_sample_contract.v1"),
    _scenario("missing_run_start", "Missing Run-start marker", "semantic_alignment", "run_signature_boundary_contract.v1"),
    _scenario("missing_run_end", "Missing Run-end marker", "semantic_alignment", "run_signature_boundary_contract.v1"),
    _scenario("corrupt_semantic_frame", "Corrupt semantic frame", "marker_decode", "phase4a_semantic_crc.v1"),
    _scenario("conflicting_semantic_frame", "Conflicting semantic frame", "marker_normalization", "semantic_event_conflict_contract.v1"),
    _scenario("ambiguous_sd_match", "Ambiguous SD match", "sd_matching", "sd_signature_uniqueness.v1"),
    _scenario("wrong_run_signature", "Wrong Run signature", "sd_matching", "run_signature_exact_match.v1"),
    _scenario("excessive_affine_residual", "Excessive affine residual", "synchronization", "phase4b_affine_residual_qc.v1"),
    _scenario("excessive_clock_drift", "Excessive clock drift", "synchronization", "phase4b_clock_drift_qc.v1"),
    _scenario("railed_channel", "Railed channel", "extraction_qc", "channel_rail_qc.v1"),
    _scenario("nonfinite_channel", "Nonfinite channel value", "extraction_qc", "finite_channel_contract.v1"),
    _scenario("refresh_verification_failure", "Refresh-verification failure", "refresh_qc", "phase6b_refresh_verification.v1"),
    _scenario("retained_interval_refresh_departure", "Retained-interval refresh departure", "refresh_qc", "retained_interval_refresh_qc.v1"),
    _scenario("screenshot_failure", "Screenshot failure", "refresh_qc", "phase6b_screenshot_evidence.v1"),
    _scenario("writer_queue_saturation", "Writer queue saturation", "acquisition_writer", "writer_queue_capacity.v1"),
    _scenario(
        "failure_during_immutable_publication",
        "Failure during immutable publication",
        "immutable_publication",
        "atomic_publication_contract.v1",
        publication_action="quarantine_staging_then_retry",
    ),
    _scenario(
        "failure_after_publication_before_registry",
        "Failure after immutable publication before registry",
        "registry_registration",
        "publication_registry_recovery.v1",
        disposition="recover_verified_publication",
        retry_same_slot=False,
        publication_action="recover_canonical_registry_entry",
        message="The verified immutable publication is recovered into the registry without recomputation.",
    ),
    _scenario("failed_odd_slot", "Failed odd slot", "campaign_progression", "frozen_odd_even_slot_state.v1"),
    _scenario("failed_even_slot", "Failed even slot", "campaign_progression", "frozen_odd_even_slot_state.v1"),
    _scenario(
        "application_restart",
        "Application restart during campaign",
        "campaign_restart",
        "persisted_campaign_recovery.v1",
        disposition="interrupt_then_resume",
        retry_same_slot=True,
        message="The campaign resumes from persisted state at the same unsealed slot.",
    ),
    _scenario(
        "corrupt_prior_extraction",
        "Corrupt prior extraction",
        "run_extraction_reuse",
        "ordinary_extraction_verification.v1",
        disposition="fail_closed_until_explicit_regeneration",
        retry_same_slot=False,
        publication_action="preserve_corrupt_extraction",
    ),
    _scenario(
        "corrupt_prior_analysis",
        "Corrupt prior analysis",
        "analysis_reuse",
        "ordinary_analysis_verification.v1",
        disposition="fail_closed_preserve_append_only_history",
        retry_same_slot=False,
        publication_action="preserve_corrupt_analysis",
    ),
    _scenario(
        "corrupt_prior_report",
        "Corrupt prior report",
        "report_reuse",
        "ordinary_report_verification.v1",
        disposition="fail_closed_preserve_append_only_history",
        retry_same_slot=False,
        publication_action="preserve_corrupt_report",
    ),
)


def failure_scenario_policy() -> dict:
    value = {
        "schema_version": "synthetic_failure_scenario_policy.v1",
        "policy_id": FAILURE_SCENARIO_POLICY_ID,
        "purpose": "PIPELINE_TEST",
        "profile": "synthetic_failure_scenarios.v1",
        "execution_authority": FAILURE_SCENARIO_EXECUTION_AUTHORITY,
        "scenario_count": len(FAILURE_SCENARIOS),
        "scenarios": [asdict(item) for item in FAILURE_SCENARIOS],
        "regression_test_selectors": dict(FAILURE_SCENARIO_TEST_SELECTORS),
        "invariants": {
            "evidence_preserved": True,
            "samples_repaired": False,
            "production_state_effect": "none",
            "technical_validation_approval_effect": "none",
            "preregistration_freeze_effect": "none",
            "main_slot_consumption": "none",
            "slot_advance_on_failure": False,
        },
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


def public_failure_scenario_catalog() -> list[dict]:
    return [
        {
            **asdict(item),
            "execution_authority": FAILURE_SCENARIO_EXECUTION_AUTHORITY,
            "test_selector": FAILURE_SCENARIO_TEST_SELECTORS.get(item.scenario_id),
        }
        for item in FAILURE_SCENARIOS
    ]


def _resolve_scenarios(scenario_ids: Iterable[str] | None) -> list[FailureScenario]:
    by_id = {item.scenario_id: item for item in FAILURE_SCENARIOS}
    requested = list(scenario_ids or [])
    if not requested or requested == ["all"]:
        return list(FAILURE_SCENARIOS)
    if "all" in requested:
        raise ValueError("Synthetic failure scenario 'all' cannot be combined with specific scenarios")
    unknown = sorted(set(requested) - set(by_id))
    if unknown:
        raise ValueError("Unknown synthetic failure scenario: " + ", ".join(unknown))
    # Preserve caller order while preventing an accidental duplicate execution.
    return [by_id[item] for index, item in enumerate(requested) if item not in requested[:index]]


def _bounded_output(value: str, *, limit: int = 12_000) -> str:
    value = value.strip()
    return value if len(value) <= limit else "..." + value[-limit:]


def _failure_summary(
    completed: subprocess.CompletedProcess[str] | None,
    execution_error: str | None,
) -> str | None:
    if execution_error:
        return execution_error
    if completed is None or completed.returncode == 0:
        return None
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    for line in output.splitlines():
        cleaned = line.strip()
        if "PermissionError:" in cleaned:
            return cleaned.removeprefix("E   ")
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned.startswith("E   "):
            return cleaned.removeprefix("E   ")
    return f"The fixed regression test exited with code {completed.returncode}."


def _execute_one(spec: FailureScenario, *, temp_root: Path | None = None) -> dict:
    started = time.perf_counter()
    selector = FAILURE_SCENARIO_TEST_SELECTORS.get(spec.scenario_id)
    repository_root = Path(__file__).resolve().parents[2]
    test_exists = bool(selector) and (repository_root / str(selector).split("::", 1)[0]).is_file()
    pytest_temp_root = Path(temp_root) if temp_root is not None else (
        repository_root / ".w" / ".t" / str(os.getpid())
    )
    pytest_temp_root.mkdir(parents=True, exist_ok=True)
    scenario_key = canonical_json_sha256({"scenario_id": spec.scenario_id})[-8:]
    scenario_temp = pytest_temp_root / f"s{scenario_key}"
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        str(selector or ""),
        "--tb=short",
        "--disable-warnings",
        "-p",
        "no:cacheprovider",
        "--basetemp",
        str(scenario_temp),
    ]
    completed = None
    execution_error = None
    if test_exists:
        environment = dict(os.environ)
        environment.pop("PYTEST_ADDOPTS", None)
        environment["TMP"] = str(pytest_temp_root)
        environment["TEMP"] = str(pytest_temp_root)
        environment["TMPDIR"] = str(pytest_temp_root)
        try:
            completed = subprocess.run(
                command,
                cwd=repository_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
                env=environment,
            )
        except subprocess.TimeoutExpired as exc:
            execution_error = f"Regression test exceeded the 180 second safety timeout: {exc}"
        except OSError as exc:
            execution_error = f"Regression test process could not start: {exc}"

    passed = bool(completed and completed.returncode == 0)
    failure_summary = _failure_summary(completed, execution_error)
    combined_output = (
        f"{completed.stdout or ''}\n{completed.stderr or ''}" if completed else ""
    )
    failure_kind = None
    if not passed:
        if execution_error:
            failure_kind = "process_error"
        elif not test_exists:
            failure_kind = "configuration_error"
        elif "ERROR at setup" in combined_output:
            failure_kind = "test_setup_error"
        else:
            failure_kind = "regression_failure"
    checks = {
        "fixed_test_selector_registered": bool(selector),
        "test_source_available": test_exists,
        "fault_injection_regression_passed": passed,
    }
    return {
        **asdict(spec),
        "schema_version": "synthetic_failure_scenario_result.v2",
        "execution_authority": FAILURE_SCENARIO_EXECUTION_AUTHORITY,
        "test_selector": selector,
        "test_source_available": test_exists,
        "test_exit_code": completed.returncode if completed else None,
        "test_stdout": _bounded_output(completed.stdout) if completed else "",
        "test_stderr": _bounded_output(completed.stderr) if completed else "",
        "execution_error": execution_error,
        "failure_kind": failure_kind,
        "failure_summary": failure_summary,
        "pytest_temp_authority": "diagnostic_workspace_local.v1",
        "operator_message": (
            spec.operator_message
            if passed else
            f"The detector was not exercised because the regression test could not complete: {failure_summary}"
        ),
        "injection_applied": passed,
        "detected": passed,
        "detector_exercised": passed,
        "observed_detector_contract": spec.detector_contract if passed else None,
        "samples_repaired": False,
        "evidence_preserved": True,
        "slot_advanced": False,
        "production_state_effect": "none",
        "technical_validation_approval_effect": "none",
        "main_slot_consumption": "none",
        "checks": checks,
        "status": "pass" if all(checks.values()) else "fail",
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
    }


def execute_failure_scenarios(
    scenario_ids: Iterable[str] | None = None,
    *,
    progress: Callable[[dict], None] | None = None,
    temp_root: Path | None = None,
) -> dict:
    """Execute the fixed regression test bound to every selected fault scenario."""

    # eeg-review E6: they run pytest in the repository (cwd = the repository, writing .w/.t there),
    # outside the Main test root; never in Main test mode.
    from eeg import main_test_mode

    main_test_mode.refuse_repository_write(
        "the Diagnostics synthetic failure scenarios (pytest run in the repository, writing .w/.t)"
    )
    started = time.perf_counter()
    selected = _resolve_scenarios(scenario_ids)
    results = []
    for index, spec in enumerate(selected, start=1):
        if progress:
            progress(
                {
                    "stage": "failure_scenario",
                    "phase": "started",
                    "scenario_id": spec.scenario_id,
                    "completed": index - 1,
                    "total": len(selected),
                }
            )
        result = _execute_one(spec, temp_root=temp_root)
        results.append(result)
        if progress:
            progress(
                {
                    "stage": "failure_scenario",
                    "phase": "completed",
                    "scenario_id": spec.scenario_id,
                    "completed": index,
                    "total": len(selected),
                    "result": result,
                }
            )
    failed = [item["scenario_id"] for item in results if item["status"] != "pass"]
    return {
        "schema_version": "synthetic_failure_scenario_report.v2",
        "execution_authority": FAILURE_SCENARIO_EXECUTION_AUTHORITY,
        "policy": failure_scenario_policy(),
        "selected_scenario_ids": [item.scenario_id for item in selected],
        "scenario_count": len(results),
        "passed_count": len(results) - len(failed),
        "failed_scenario_ids": failed,
        "results": results,
        "status": "pass" if not failed else "fail",
        "elapsed_wall_time_s": round(time.perf_counter() - started, 6),
        "production_eligibility": False,
        "scientific_output_created": False,
    }


__all__ = [
    "FAILURE_SCENARIO_POLICY_ID",
    "FAILURE_SCENARIO_EXECUTION_AUTHORITY",
    "FAILURE_SCENARIOS",
    "FAILURE_SCENARIO_TEST_SELECTORS",
    "execute_failure_scenarios",
    "failure_scenario_policy",
    "public_failure_scenario_catalog",
]
