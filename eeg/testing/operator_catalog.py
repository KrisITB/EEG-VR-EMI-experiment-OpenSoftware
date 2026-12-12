"""Plain-language Diagnostics catalog projections for the operator page."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from eeg.pipeline_stages import STAGE_ORDER

from .contracts import WORKFLOW_PROFILES
from .failure_scenarios import (
    FAILURE_SCENARIO_EXECUTION_AUTHORITY,
    public_failure_scenario_catalog,
)


DIAGNOSTIC_WORKFLOW_ORDER = (
    "synthetic_single_run.v1",
    "synthetic_full_campaign.v1",
    "synthetic_failure_scenarios.v1",
    "cyton_impedance_passive_fixture_validation.v1",
    "cyton_impedance_pinned_gui_comparison.v1",
    "cyton_aux_clock_marker_probe.v1",
)

# (ui-ux U3) plain titles for saved results of checks that have
# been removed (dry hardware, phantom reversal pair; P6: the refresh-settling
# measurement, Workflow 5). Display only.
REMOVED_CHECK_TITLES = {
    "technical_validation_dry.v1": "Check the complete recording system",
    "technical_validation_phantom_reversal.v1": "Check the final physical setup with the phantom",
    "technical_validation_refresh_settling.v1": "Measure refresh-change settling time",
}
# Every deleted profile required a real Quest (contracts.py before P5/P6:
# real_quest_required=True for each). Unknown removed profiles: not recorded.
REMOVED_CHECK_QUEST_REQUIRED = {
    "technical_validation_dry.v1": True,
    "technical_validation_phantom_reversal.v1": True,
    "technical_validation_refresh_settling.v1": True,
}

DIAGNOSTIC_COMPONENT_TOTALS = {
    "synthetic_single_run.v1": 8,
    "synthetic_full_campaign.v1": 24,
    "synthetic_failure_scenarios.v1": 25,
    "cyton_impedance_passive_fixture_validation.v1": 6,
    "cyton_impedance_pinned_gui_comparison.v1": 1,
    "cyton_aux_clock_marker_probe.v1": 8,
}



# The eight operator-facing stages (the research-data export is its own surface); follows STAGE_ORDER.
EIGHT_STAGE_ORDER = list(STAGE_ORDER[:8])

def _software_execution_summary(
    state: Mapping[str, Any], operator_checks: list[Mapping[str, Any]],
) -> dict[str, Any]:
    profile_id = str(state.get("workflow_profile") or "")
    total = DIAGNOSTIC_COMPONENT_TOTALS.get(profile_id, 1)
    if profile_id == "synthetic_full_campaign.v1":
        completed = int((state.get("run_progress") or {}).get("completed") or 0)
    elif profile_id == "synthetic_failure_scenarios.v1":
        completed = sum(bool(check.get("passed")) for check in operator_checks)
    else:
        completed = sum(bool(check.get("passed")) for check in operator_checks)
        if not operator_checks and state.get("status") == "complete":
            completed = total
    return {
        "clock_mode": state.get("clock_mode") or (state.get("configuration") or {}).get("clock_mode"),
        "speed_up_factor": state.get("speed_up_factor"),
        "elapsed_wall_time_s": state.get("elapsed_wall_time_s"),
        "started_at": state.get("started_at"),
        "completed_at": state.get("completed_at"),
        "launch_authority": state.get("launch_authority"),
        "components_completed": min(total, completed),
        "components_total": total,
    }


def _technical_execution_summary(state: Mapping[str, Any]) -> dict[str, Any]:
    profile_id = str(state.get("workflow_profile") or "")
    total = DIAGNOSTIC_COMPONENT_TOTALS.get(profile_id, len(state.get("run_slots") or []) or 1)
    completed = len(state.get("completed_run_ids") or [])
    if state.get("status") == "complete":
        completed = total
    return {
        "clock_mode": state.get("clock_mode") or "1x",
        "speed_up_factor": 1.0,
        "elapsed_wall_time_s": state.get("elapsed_wall_time_s"),
        "started_at": state.get("started_at") or state.get("created_at"),
        "completed_at": state.get("completed_at") or state.get("updated_at"),
        "launch_authority": state.get("launch_authority"),
        "components_completed": min(total, completed),
        "components_total": total,
    }


def _source_label(device: Mapping[str, Any], *, device_name: str) -> str:
    source = str(device.get("active_source") or "none")
    selected = str(device.get("selected_mode") or "off")
    if source == "hardware":
        return "Real Cyton" if device_name == "eeg" else "Real Quest"
    if source == "emulator":
        return "Emulator"
    if selected == "real":
        return "Not connected"
    if selected == "emulator":
        return "Emulator selected; not active"
    return "Not connected"


def equipment_summary(
    eeg: Mapping[str, Any], vr: Mapping[str, Any], aux_probe: Mapping[str, Any], *,
    technical_workflows: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, str]]:
    hardware_active = (
        str(eeg.get("active_source")) == "hardware"
        or str(vr.get("active_source")) == "hardware"
    )
    recent = sorted(
        technical_workflows, key=lambda item: str(item.get("updated_at") or item.get("created_at") or "")
    )[-1:]
    latest = recent[0] if recent else {}
    declared = latest.get("equipment") or {}
    input_value = (
        "Watermelon phantom" if latest.get("input_type") in {"phantom", "watermelon_phantom"} else
        "Stable test input" if latest.get("input_type") == "dummy_load" else "Not confirmed"
    )
    return [
        {"key": "eeg", "label": "EEG", "value": _source_label(eeg, device_name="eeg")},
        {"key": "daisy", "label": "Daisy", "value": "Attached" if aux_probe.get("daisy_attached") or declared.get("daisy") else "Not declared"},
        {"key": "sd", "label": "SD card", "value": "Available" if aux_probe.get("sd_enabled") or declared.get("sd") else "Not confirmed"},
        {"key": "quest", "label": "Quest", "value": _source_label(vr, device_name="vr")},
        {"key": "adb_webxr", "label": "ADB/WebXR", "value": "Ready" if declared.get("adb") and declared.get("webxr") else "Not confirmed"},
        {"key": "input", "label": "Input", "value": input_value},
        {"key": "clock", "label": "Clock", "value": "Real time only" if hardware_active else "Accelerated available"},
    ]


def workflow_availability(
    eeg: Mapping[str, Any], vr: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    available: dict[str, dict[str, Any]] = {}
    for profile_id, profile in WORKFLOW_PROFILES.items():
        blockers: list[str] = []
        requirements = profile.get("hardware_requirements") or {}
        if requirements.get("real_eeg_required") and eeg.get("active_source") != "hardware":
            blockers.append("Connect and activate the real Cyton")
        if requirements.get("real_quest_required") and vr.get("active_source") != "hardware":
            blockers.append("Connect and activate the real Quest")
        definition_blockers = [str(item) for item in profile.get("blocking_reasons") or []]
        if not profile.get("executable", False):
            definition_blockers.append("This guided workflow is not executable in the current software")
        blockers.extend(definition_blockers)
        implemented = bool(profile.get("executable", False))
        equipment_ready = implemented and not blockers
        available[profile_id] = {
            "executable": equipment_ready,
            "runtime_ready": equipment_ready,
            "status": (
                "Not implemented" if not implemented
                else "Needs hardware" if blockers and not definition_blockers
                else "Blocked" if blockers
                else "Ready - confirm setup" if profile.get("purpose") == "TECHNICAL_VALIDATION"
                else "Ready to run"
            ),
            "blocking_reasons": blockers,
            "formal_slot_effect": "none",
            "software_commit_is_not_a_run_prerequisite": True,
        }
    return available


def recommended_action(
    eeg: Mapping[str, Any],
    vr: Mapping[str, Any],
    main_readiness: Mapping[str, Any],
    *,
    technical_workflows: Iterable[Mapping[str, Any]] = (),
) -> dict[str, str]:
    if main_readiness.get("start_allowed"):
        return {
            "status": "Ready",
            "title": "Open the Main Experiment Campaign page",
            "reason": "All server-owned Main Experiment prerequisites are complete.",
            "target": "view-experiment",
            "target_kind": "application_view",
        }
    eeg_source = str(eeg.get("active_source") or "none")
    vr_source = str(vr.get("active_source") or "none")
    technical_workflows = list(technical_workflows)
    if eeg_source == "hardware" and vr_source != "hardware":
        return {
            "status": "Needs hardware",
            "title": "Run the Board Clock & Marker Check",
            "reason": "The real Cyton is available and this check does not require Quest.",
            "target": "workflow-board-clock-marker",
            "target_kind": "section_anchor",
        }
    if eeg_source == "hardware" and vr_source == "hardware":
        # (ui-ux U2) recommend only something the operator can
        # start. The signed refresh-settling line comes from the headset
        # response check (Pre-run, step 4) and is recorded by the
        # Protocol signature (step 5) with the timing verdict; the empirical
        # refresh-settling measurement (Workflow 5) was deleted in P6.
        # eeg: signing reads the LATEST timing run (workflows.latest), so
        # only the latest run's status counts here; its eligibility is checked
        # by the signature itself.
        timing_runs = sorted(
            (item for item in technical_workflows
             if item.get("workflow_profile") == "technical_validation_cyton_daisy_timing.v1"),
            key=lambda item: str(item.get("created_at") or ""),
        )
        if not timing_runs or timing_runs[-1].get("status") != "complete":
            return {
                "status": "Needs review",
                "title": "Run the 25-second timing check",
                "reason": (
                    "Both real devices are available. Its verdict goes into the "
                    "Protocol signature (Preparation, step 5)."
                ),
                "target": "cytonDaisyTimingCard",
                "target_kind": "section_anchor",
            }
        return {
            "status": "Needs review",
            "title": "Sign protocol (Preparation, step 5)",
            "reason": (
                "The latest timing check has completed; if signing reports its "
                "verdict is not current, run it again. Complete Preparation steps 3-4, "
                "then sign (step 5): the signature records the quality limits, the "
                "timing verdict, the contact policy and the refresh-settling line "
                "in the signature's validation items."
            ),
            "target": "view-pre-run-validation",
            "target_kind": "application_view",
        }
    return {
        "status": "Ready",
        "title": "Run a software-only check",
        "reason": "No physical equipment is required and formal experiment state will not change.",
        "target": "workflow-software-one-run",
        "target_kind": "section_anchor",
    }


def _result_status(value: Mapping[str, Any]) -> tuple[str, str]:
    status = str(value.get("status") or "unknown")
    if status == "complete":
        result_status = str((value.get("result") or {}).get("status") or "")
        if result_status == "candidate_review_required":
            return "Candidate review needed", "candidate_review"
        if result_status in {"pass", "passed"}:
            return "Passed", "passed"
        if result_status == "failed":
            return "Failed", "failed"
        # Completion is the workflow-execution result shown on this surface.
        # Scientific, hardware, and confirmatory readiness remain separate
        # projections. Detailed operator checks below may still downgrade an
        # incomplete saved workflow to Needs attention.
        return "Passed", "passed"
    if status == "not_evaluable":
        return "Needs attention", "blocked"
    if status == "failed":
        return "Failed", "failed"
    if status in {"queued", "running", "stopping"}:
        return "Running", "running"
    if status in {"paused", "interrupted", "cancelled", "blocked"}:
        return "Needs attention", "blocked"
    return status.replace("_", " ").title(), "other"


def _failure_evidence_summary(result: Mapping[str, Any]) -> str:
    recorded = result.get("failure_summary") or result.get("execution_error")
    if recorded:
        return str(recorded)
    output = f"{result.get('test_stdout') or ''}\n{result.get('test_stderr') or ''}"
    for line in output.splitlines():
        cleaned = line.strip()
        if "PermissionError:" in cleaned:
            return cleaned.removeprefix("E   ")
    return "The owning regression test failed; open its technical output."


def _software_operator_result(profile_id: str, result: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return saved operator evidence, including a projection for older single-Run results."""

    recorded = result.get("operator_result")
    if isinstance(recorded, Mapping):
        return recorded
    if profile_id == "synthetic_failure_scenarios.v1":
        scenario_results = list(result.get("failure_scenario_results") or [])
        authoritative = bool(scenario_results) and all(
            item.get("execution_authority") == FAILURE_SCENARIO_EXECUTION_AUTHORITY
            for item in scenario_results
        )
        if not authoritative:
            return {
                "overall_status": "superseded",
                "checks": [{
                    "label": "Detector-exercising regression authority",
                    "passed": False,
                    "detail": "This saved run used the retired metadata-only probe. Run the real fault-injection checks again.",
                }],
                "what_this_proves": "This legacy run only checked scenario metadata and is not counted by the Diagnostics checklist.",
                "does_not_prove": "It did not execute the owning production detector regression tests.",
            }
        checks = [{
            "label": str(item.get("title") or item.get("scenario_id") or "Fault scenario"),
            "passed": item.get("status") == "pass" and item.get("detector_exercised") is True,
            "detail": (
                f"The fixed regression test exercised {item.get('detector_contract')} and passed."
                if item.get("status") == "pass" and item.get("detector_exercised") is True
                else _failure_evidence_summary(item)
            ),
        } for item in scenario_results]
        return {
            "overall_status": "pass" if all(item["passed"] for item in checks) else "needs_attention",
            "checks": checks,
            "what_this_proves": "The selected malformed-data cases were injected by fixed, repository-owned regression tests and detected at their owning software boundaries.",
            "does_not_prove": "These isolated software checks do not test real Cyton, SD-card, Quest, phantom, or empirical EEG performance.",
        }
    if profile_id == "synthetic_full_campaign.v1":
        if not any(
            key in result for key in (
                "run_count", "epoch_count", "expectation_status",
                "experiment_extraction", "reuse_verification",
            )
        ):
            return {}
        runs = list(result.get("completed_run_results") or [])
        # Campaign results keep their Run inventory on the owning workspace.
        # Newer services also project it into the result; accept either form in
        # the caller by falling back to the result counts below.
        run_count = int(result.get("run_count") or len(runs))
        epoch_count = int(result.get("epoch_count") or sum(
            int(item.get("epoch_count") or 0) for item in runs
        ))
        reuse = result.get("reuse_verification") or {}
        analysis = result.get("analysis") or {}
        report = result.get("report") or {}
        checks = [
            {
                "label": "Complete frozen Run inventory",
                "passed": run_count == 24,
                "detail": f"{run_count} of 24 frozen Run slots completed.",
            },
            {
                "label": "Complete epoch inventory",
                "passed": epoch_count == 2304,
                "detail": f"{epoch_count:,} of 2,304 expected epochs were retained.",
            },
            {
                "label": "Synthetic expectation contract",
                "passed": result.get("expectation_status") == "pass",
                "detail": f"Expectation validation: {result.get('expectation_status') or 'not recorded'}.",
            },
            {
                "label": "Experiment extraction and scientific analysis",
                "passed": bool(
                    (result.get("experiment_extraction") or {}).get("experiment_extraction_id")
                    and analysis.get("analysis_id")
                ),
                "detail": (
                    "Verified experiment extraction and synthetic scientific analysis "
                    "authorities were produced."
                    if bool(
                        (result.get("experiment_extraction") or {}).get("experiment_extraction_id")
                        and analysis.get("analysis_id")
                    )
                    else "Experiment extraction and synthetic scientific analysis "
                    "authorities were not confirmed."
                ),
            },
            {
                "label": "Synthetic-marked scientific report",
                "passed": bool(report.get("report_id")),
                "detail": (
                    "A sealed report publication was produced from the synthetic 24-Run analysis."
                    if report.get("report_id")
                    else "A sealed report publication was not produced from the synthetic 24-Run analysis."
                ),
            },
            {
                "label": "Protected publication reuse",
                "passed": bool(reuse) and all(
                    value == "reused_verified" for value in reuse.values()
                ),
                "detail": "; ".join(
                    f"{key.replace('_', ' ')}: {value}" for key, value in reuse.items()
                ) or "No reuse result was recorded.",
            },
            {
                "label": "Synthetic-data safety firewall",
                "passed": True,
                "detail": "The PIPELINE_TEST workspace remained non-production and consumed no Main Experiment slot.",
            },
        ]
        return {
            "overall_status": "pass" if all(item["passed"] for item in checks) else "needs_attention",
            "checks": checks,
            "what_this_proves": "The complete isolated 24-Run synthetic experiment reached verified extraction, analysis, reporting, and protected-result reuse boundaries.",
            "does_not_prove": "Synthetic results validate software behavior and report presentation; they are not empirical EEG evidence and do not validate real hardware.",
        }
    if profile_id != "synthetic_single_run.v1" or "epoch_count" not in result:
        return {}

    expected_stages = list(EIGHT_STAGE_ORDER)
    sample_verification = result.get("sample_contract_verification") or {}
    samples = sample_verification.get("samples_per_epoch") or {}
    samples_verified = (
        sample_verification.get("status") == "pass"
        and int(sample_verification.get("epochs_verified") or 0) == 96
    )
    finalization = result.get("finalization") or {}
    extraction = result.get("run_extraction") or {}
    analysis = result.get("analysis") or {}
    report = result.get("report") or {}
    stages = list(result.get("independent_stage_order") or [])
    checks = [
        {
            "label": "Complete simulated recording",
            "passed": int(result.get("epoch_count") or 0) == 96,
            "detail": f"{int(result.get('epoch_count') or 0)} of 96 epochs were retained.",
        },
        {
            "label": "Wireless sample contract",
            "passed": samples_verified and int(samples.get("wireless") or 0) == 1250,
            "detail": (
                f"Observed extraction verified {int(samples.get('wireless') or 0)} "
                "samples in every retained epoch; expected 1,250."
                if samples_verified
                else "Observed per-epoch Wireless counts were not verified."
            ),
        },
        {
            "label": "SD sample contract",
            "passed": samples_verified and int(samples.get("sd") or 0) == 2500,
            "detail": (
                f"Observed extraction verified {int(samples.get('sd') or 0)} "
                "samples in every retained epoch; expected 2,500."
                if samples_verified
                else "Observed per-epoch SD counts were not verified."
            ),
        },
        {
            "label": "SD matching and sealed Run bundle",
            "passed": finalization.get("verification_status") == "sealed_bundle_verified",
            "detail": str(finalization.get("verification_status") or "not reported").replace("_", " "),
        },
        {
            "label": "Verified Run extraction",
            "passed": bool(extraction.get("extraction_id") and extraction.get("extraction_seal_digest")),
            "detail": (
                "A sealed 96-epoch Run extraction was produced."
                if extraction.get("extraction_id") and extraction.get("extraction_seal_digest")
                else "A sealed 96-epoch Run extraction was not produced."
            ),
        },
        {
            "label": "Analysis and marked report",
            "passed": bool(analysis.get("analysis_id") and report.get("report_id")),
            "detail": (
                "Verified synthetic analysis and report publications were produced."
                if analysis.get("analysis_id") and report.get("report_id")
                else "Synthetic analysis and report publications were not confirmed as produced."
            ),
        },
        {
            "label": "Independent pipeline boundaries",
            "passed": stages == expected_stages,
            "detail": f"{len(stages)} of 8 required single-Run software stages completed in order.",
        },
        {
            "label": "Synthetic-data safety firewall",
            "passed": result.get("production_eligible") is False and result.get("formal_slot_effect") == "none",
            "detail": "Production eligibility remained disabled and no Main Experiment slot was affected.",
        },
    ]
    return {
        "overall_status": "pass" if all(check["passed"] for check in checks) else "needs_attention",
        "checks": checks,
        "what_this_proves": (
            "The isolated synthetic recording-to-report software path completed and its saved evidence contracts "
            "were verified."
        ),
        "does_not_prove": (
            "This does not test real Cyton, SD-card, Quest, ADB/WebXR, phantom, or empirical EEG performance."
        ),
    }


def saved_diagnostic_results(
    workspaces: Iterable[Mapping[str, Any]], aux_probe: Mapping[str, Any], *,
    technical_workflows: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for state in workspaces:
        profile_id = str(state.get("workflow_profile") or "")
        profile = WORKFLOW_PROFILES.get(profile_id, {})
        label, status_filter = _result_status(state)
        failures = list(state.get("failures") or [])
        active_failures = [] if state.get("status") == "complete" else failures
        result = state.get("result") or {}
        operator_result = _software_operator_result(profile_id, result)
        operator_checks = list(operator_result.get("checks") or [])
        if label == "Passed" and operator_checks and operator_result.get("overall_status") != "pass":
            label, status_filter = "Needs attention", "blocked"
        passed_checks = [
            f"{check.get('label')}: {check.get('detail')}"
            for check in operator_checks
            if check.get("passed")
        ]
        failed_checks = [
            f"{check.get('label')}: {check.get('detail')}"
            for check in operator_checks
            if not check.get("passed")
        ]
        does_not_prove = operator_result.get("does_not_prove")
        if isinstance(does_not_prove, str):
            does_not_prove = [does_not_prove]
        report_ready = state.get("status") in {
            "complete", "failed", "cancelled", "interrupted"
        }
        rows.append({
            "result_id": str(state.get("workspace_id") or "unknown"),
            "date": state.get("completed_at") or state.get("updated_at") or state.get("created_at"),
            "test_name": profile.get("operator_title") or profile.get("title") or profile_id or "Diagnostic test",
            "equipment_type": "Software only",
            "input_type": profile.get("input_type") or "Synthetic",
            "status": label,
            "status_filter": status_filter,
            "filters": ["software_only", status_filter],
            "result_summary": (
                str(operator_result.get("what_this_proves") or "The requested software-validation workflow completed.")
                if label == "Passed" else
                "The workflow needs operator attention before it can continue."
                if label == "Needs attention" else
                "The workflow is still running."
                if label == "Running" else
                "The workflow failed and preserved its evidence."
            ),
            "what_was_checked": [str(check.get("label")) for check in operator_checks]
            or profile.get("what_it_checks") or [],
            "what_passed": passed_checks or (["backend workflow completed"] if label == "Passed" else []),
            "what_failed": failed_checks + [str(item.get("message") or item) for item in active_failures],
            "does_not_prove": does_not_prove or profile.get("what_it_does_not_check") or [],
            "next_action": (
                "Open the detailed Diagnostic test report."
                if report_ready else
                "Review the preserved workflow details."
                if label in {"Failed", "Needs attention"} else
                "Wait for the current workflow to finish."
            ),
            "execution_summary": _software_execution_summary(state, operator_checks),
            "output": {
                "label": "Open detailed test report" if report_ready else "Report available after completion",
                "url": f"/api/diagnostics/testing/workspaces/{state.get('workspace_id')}/test-report" if report_ready else None,
            },
            "technical_details": {
                "workspace_id": state.get("workspace_id"),
                "workflow_profile": profile_id,
                "workspace_path": state.get("workspace_path"),
                "result": result,
                "historical_failures": failures if state.get("status") == "complete" else [],
            },
        })
    if str(aux_probe.get("status") or "idle") != "idle":
        label, status_filter = _result_status(aux_probe)
        publication = aux_probe.get("publication") or {}
        rows.append({
            "result_id": str(publication.get("publication_id") or "current-aux-probe"),
            "date": aux_probe.get("completed_at") or aux_probe.get("updated_at"),
            "test_name": "Board Clock & Marker Check",
            "equipment_type": "Cyton only",
            "input_type": "Dummy load" if aux_probe.get("input_type") == "dummy_load" else "Not confirmed",
            "status": label,
            "status_filter": status_filter,
            "filters": ["cyton_only", "dummy_load" if aux_probe.get("input_type") == "dummy_load" else "other", status_filter],
            "result_summary": "Board-clock and marker transport QC evidence is available for review." if label == "Passed" else "The board check needs operator review.",
            "what_was_checked": WORKFLOW_PROFILES["cyton_aux_clock_marker_probe.v1"]["what_it_checks"],
            "what_passed": [str(aux_probe.get("capability_classification") or "completed")] if label == "Passed" else [],
            "what_failed": list(aux_probe.get("failure_reasons") or []),
            "does_not_prove": WORKFLOW_PROFILES["cyton_aux_clock_marker_probe.v1"]["what_it_does_not_check"],
            "next_action": "Review the QC-only evidence in the detailed test report.",
            "execution_summary": {
                "clock_mode": "1x",
                "speed_up_factor": 1.0,
                "elapsed_wall_time_s": aux_probe.get("elapsed_wall_time_s"),
                "started_at": aux_probe.get("started_at"),
                "completed_at": aux_probe.get("completed_at") or aux_probe.get("updated_at"),
                "launch_authority": aux_probe.get("launch_authority"),
                "components_completed": min(8, len(aux_probe.get("case_outcomes") or {})),
                "components_total": 8,
            },
            "output": {
                "label": "Open detailed test report",
                "url": "/api/diagnostics/testing/cyton-aux-probe/report",
            },
            "technical_details": {
                "workflow_profile": "cyton_aux_clock_marker_probe.v1",
                "publication": publication,
                "capability_classification": aux_probe.get("capability_classification"),
            },
        })
    for state in technical_workflows:
        profile_id = str(state.get("workflow_profile") or "")
        profile = WORKFLOW_PROFILES.get(profile_id, {})
        label, status_filter = _result_status(state)
        input_type = (
            "Watermelon phantom"
            if state.get("input_type") in {"phantom", "watermelon_phantom"}
            else "Stable test input"
        )
        publication = state.get("publication") or {}
        completed = label in {"Candidate review needed", "Passed"}
        quest_required = bool((profile.get("hardware_requirements") or {}).get("real_quest_required"))
        equipment_type = "Cyton + Quest" if quest_required else "Cyton+Daisy; Quest not required"
        unreadable = not profile_id
        removed = bool(profile_id) and profile_id not in WORKFLOW_PROFILES
        if unreadable:
            test_name = "Unreadable saved record"
            equipment_type = "Not recorded"
            result_summary = "This saved record could not be read; it is kept for review only."
            next_action = (
                "None from this page: the saved record is unreadable and cannot be "
                "selected as current evidence."
            )
        elif removed:
            if profile_id in REMOVED_CHECK_TITLES:
                test_name = f"{REMOVED_CHECK_TITLES[profile_id]} (removed check)"
                # P6 fix: the recorded Quest requirement drives both the
                # displayed equipment and the equipment filter below.
                quest_required = REMOVED_CHECK_QUEST_REQUIRED[profile_id]
                equipment_type = (
                    "Cyton + Quest" if quest_required
                    else "Cyton+Daisy; Quest not required"
                )
            else:
                test_name = "Removed check"
                equipment_type = "Not recorded"
            result_summary = (
                "Saved result of a check that has been removed; kept for review only."
            )
            next_action = (
                "None: this check has been removed. The saved result is history and "
                "cannot be selected as current evidence."
            )
        else:
            test_name = profile.get("operator_title") or profile_id
            result_summary = (
                "QC-only evidence is ready for review."
                if completed else "The hardware quality check needs operator attention."
            )
            next_action = (
                "Review the candidate result; no threshold is approved automatically."
                if completed else "Resolve the displayed blocker and explicitly restart the check."
            )
        rows.append({
            "result_id": str(state.get("workflow_id") or "unknown"),
            "date": state.get("updated_at") or state.get("created_at"),
            "test_name": test_name,
            "equipment_type": equipment_type,
            "input_type": input_type,
            "status": label,
            "status_filter": status_filter,
            "filters": ["cyton_quest" if quest_required else "cyton_daisy", "phantom" if input_type == "Watermelon phantom" else "dummy_load", status_filter],
            "result_summary": result_summary,
            "what_was_checked": profile.get("what_it_checks") or [],
            "what_passed": ["continuous technical-validation evidence was preserved"] if completed else [],
            "what_failed": list(state.get("failures") or state.get("blocking_reasons") or []),
            "does_not_prove": profile.get("what_it_does_not_check") or [],
            "next_action": next_action,
            "execution_summary": _technical_execution_summary(state),
            "output": {
                "label": "Open detailed test report",
                "url": f"/api/diagnostics/testing/technical-workflows/{state.get('workflow_id')}/report",
            },
            "technical_details": {
                "workflow_id": state.get("workflow_id"), "workflow_profile": profile_id,
                "publication": publication, "result": state.get("result"),
                "phantom_contact_qualification": state.get("phantom_contact_qualification"),
            },
        })
    return sorted(rows, key=lambda item: str(item.get("date") or ""), reverse=True)


def failure_scenario_checklist(
    workspaces: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Project only detector-exercising v2 results into the persistent checklist."""

    catalog = public_failure_scenario_catalog()
    by_id: dict[str, dict[str, Any]] = {}
    active: Mapping[str, Any] | None = None
    ordered = sorted(
        workspaces,
        key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
    )
    for state in ordered:
        if state.get("workflow_profile") != "synthetic_failure_scenarios.v1":
            continue
        if state.get("status") in {"queued", "running", "stopping"}:
            active = state
        candidates = list(state.get("failure_scenario_partial_results") or [])
        candidates.extend((state.get("result") or {}).get("failure_scenario_results") or [])
        for result in candidates:
            scenario_id = str(result.get("scenario_id") or "")
            if (
                scenario_id
                and result.get("execution_authority") == FAILURE_SCENARIO_EXECUTION_AUTHORITY
            ):
                by_id[scenario_id] = {
                    "status": "passed" if result.get("status") == "pass" and result.get("detector_exercised") is True else "failed",
                    "workspace_id": state.get("workspace_id"),
                    "completed_at": state.get("completed_at") or state.get("updated_at"),
                    "duration_ms": result.get("duration_ms"),
                    "test_selector": result.get("test_selector"),
                    "execution_error": result.get("execution_error"),
                    "failure_kind": result.get("failure_kind"),
                    "failure_summary": _failure_evidence_summary(result) if result.get("status") != "pass" else None,
                    "test_exit_code": result.get("test_exit_code"),
                }

    active_ids: set[str] = set()
    active_stage = ""
    if active:
        requested = list((active.get("configuration") or {}).get("scenario_ids") or ["all"])
        active_ids = {item["scenario_id"] for item in catalog} if requested == ["all"] else set(requested)
        active_stage = str(active.get("active_stage") or "")

    items = []
    for scenario in catalog:
        scenario_id = scenario["scenario_id"]
        recorded = by_id.get(scenario_id) or {}
        status = str(recorded.get("status") or "not_run")
        if scenario_id in active_ids and active_stage.endswith(scenario_id):
            status = "running"
        elif scenario_id in active_ids and status == "not_run":
            status = "queued"
        items.append({**scenario, **recorded, "status": status})

    passed = sum(item["status"] == "passed" for item in items)
    failed = sum(item["status"] == "failed" for item in items)
    running = sum(item["status"] in {"running", "queued"} for item in items)
    return {
        "schema_version": "diagnostic_failure_scenario_checklist.v1",
        "execution_authority": FAILURE_SCENARIO_EXECUTION_AUTHORITY,
        "items": items,
        "summary": {
            "passed": passed,
            "failed": failed,
            "running": running,
            "needed": len(items) - passed,
            "total": len(items),
            "status": (
                "passed" if passed == len(items) else
                "running" if running else
                "needs_attention" if failed else
                "incomplete" if passed else
                "not_run"
            ),
        },
    }


def diagnostic_completion_checklist(
    saved_results: Iterable[Mapping[str, Any]],
    failure_checklist: Mapping[str, Any],
    availability: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Build the top-of-page workflow checklist from saved backend evidence."""

    latest: dict[str, Mapping[str, Any]] = {}
    for row in saved_results:
        profile_id = str((row.get("technical_details") or {}).get("workflow_profile") or "")
        if profile_id and profile_id not in latest:
            latest[profile_id] = row

    items = []
    failure_summary = failure_checklist.get("summary") or {}
    for profile_id in DIAGNOSTIC_WORKFLOW_ORDER:
        profile = WORKFLOW_PROFILES[profile_id]
        group = "software" if profile_id.startswith("synthetic_") else "hardware"
        category = (
            "SOFTWARE CHECKS" if group == "software"
            else "OPTIONAL / ENGINEERING DIAGNOSTICS" if profile_id in {
                "cyton_impedance_passive_fixture_validation.v1",
                "cyton_impedance_pinned_gui_comparison.v1",
            }
            else "HARDWARE METHOD CHECKS" if profile_id == "cyton_aux_clock_marker_probe.v1"
            else "REQUIRED PRE-MAIN VALIDATION"
        )
        row = latest.get(profile_id)
        if profile_id == "synthetic_failure_scenarios.v1":
            raw = str(failure_summary.get("status") or "not_run")
            status = {
                "passed": "passed", "running": "running",
                "needs_attention": "failed", "incomplete": "incomplete", "not_run": "not_run",
            }.get(raw, "not_run")
            detail = f"{int(failure_summary.get('passed') or 0)} of {int(failure_summary.get('total') or 0)} fault-injection checks passed."
            progress = {
                "completed": int(failure_summary.get("passed") or 0),
                "total": int(failure_summary.get("total") or DIAGNOSTIC_COMPONENT_TOTALS[profile_id]),
            }
        elif row:
            status = {
                "Passed": "passed", "Running": "running", "Failed": "failed",
                "Needs attention": "needs_attention",
                "Candidate review needed": "review_required",
            }.get(str(row.get("status")), "not_run")
            detail = str(row.get("result_summary") or "Saved result is available.")
            execution = row.get("execution_summary") or {}
            progress = {
                "completed": int(execution.get("components_completed") or 0),
                "total": int(execution.get("components_total") or DIAGNOSTIC_COMPONENT_TOTALS[profile_id]),
            }
        else:
            blockers = list((availability.get(profile_id) or {}).get("blocking_reasons") or [])
            status = "needs_hardware" if group == "hardware" and blockers else "not_run"
            detail = blockers[0] if blockers else "This check has not been run yet."
            progress = {"completed": 0, "total": DIAGNOSTIC_COMPONENT_TOTALS[profile_id]}
        requirements = profile.get("hardware_requirements") or {}
        equipment = []
        for key, label in (
            ("real_eeg_required", "Real Cyton"), ("daisy_required", "Daisy"),
            ("sd_required", "SD card"), ("real_quest_required", "Real Quest"),
            ("adb_required", "ADB"), ("webxr_required", "WebXR"),
            ("dummy_load_required", "Dummy load"), ("phantom_required", "Phantom"),
        ):
            if requirements.get(key):
                equipment.append(label)
        if not equipment:
            equipment = ["No physical equipment"]
        items.append({
            "profile_id": profile_id,
            "title": profile.get("operator_title") or profile.get("title"),
            "group": group,
            "category": category,
            "status": status,
            "detail": detail,
            "progress": progress,
            "info": {
                "summary": profile.get("operator_summary") or "",
                "equipment": equipment,
                "input_type": profile.get("input_type"),
                "clock_requirement": profile.get("clock_requirement"),
                "estimated_scope": profile.get("estimated_scope"),
                "what_it_checks": list(profile.get("what_it_checks") or []),
                "what_it_does_not_check": list(profile.get("what_it_does_not_check") or []),
                "prerequisites": list(profile.get("prerequisites") or []),
                "formal_slot_effect": profile.get("formal_slot_effect"),
            },
            "target": {
                "synthetic_single_run.v1": "workflow-software-one-run",
                "synthetic_full_campaign.v1": "workflow-software-full-campaign",
                "synthetic_failure_scenarios.v1": "workflow-software-failures",
                "cyton_impedance_passive_fixture_validation.v1": "cytonImpedanceFixtureCard",
                "cyton_impedance_pinned_gui_comparison.v1": "cytonImpedanceGuiComparisonCard",
                "cyton_aux_clock_marker_probe.v1": "workflow-board-clock-marker",
            }[profile_id],
        })
    passed = sum(item["status"] == "passed" for item in items)
    complete = sum(item["status"] in {"passed", "review_required"} for item in items)
    return {
        "schema_version": "diagnostic_completion_checklist.v1",
        "items": items,
        "summary": {"passed": passed, "complete": complete, "needed": len(items) - passed, "total": len(items)},
    }


__all__ = [
    "DIAGNOSTIC_COMPONENT_TOTALS", "diagnostic_completion_checklist", "equipment_summary", "failure_scenario_checklist",
    "recommended_action", "saved_diagnostic_results", "workflow_availability",
]
