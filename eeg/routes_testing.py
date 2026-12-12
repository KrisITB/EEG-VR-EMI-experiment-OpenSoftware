"""Diagnostic browser API backed by one campaign service."""

from __future__ import annotations

from typing import Annotated

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import json
import uuid

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from eeg import tv_mode
from eeg.testing import ClockMode, TestingWorkflowConfig
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.run_start_purpose import frozen_mismatch_refusal
from eeg.testing.contracts import WORKFLOW_PROFILES
from eeg.testing.workspace import TestingWorkspaceError
from eeg.testing.technical_workflows import TechnicalWorkflowError
from eeg.testing.operator_catalog import (
    diagnostic_completion_checklist,
    equipment_summary,
    failure_scenario_checklist,
    recommended_action,
    saved_diagnostic_results,
    workflow_availability,
)
from eeg.testing.system_inventory import system_inventory_snapshot
from eeg.testing.reporting import render_diagnostic_test_report
from eeg.contracts.canonical_json import canonical_json_bytes
from eeg.acquisition.main_experiment import MainExperimentAuthority
from eeg.testing.cyton_aux_probe import (
    ProbeCase,
    ProbePolicy,
    StockCytonSerialProbeAdapter,
    run_probe_matrix,
)
from eeg.phantom_impedance_policy import active_phantom_policy_projection
from eeg.routes_pre_run import _SingleFlightEvaluation


def attach_result_applicability(saved_results, investigator_validation) -> None:
    """Attach saved-result applicability (the Use / Supersede / Mark
    revalidation controls) to saved technical-validation results of a LIVE
    profile. P5 fix (ui-ux) a removed check's saved result
    (dry hardware, phantom reversal pair, or any profile no longer defined)
    gets none -- it is history only."""

    for saved in saved_results:
        details = saved.get("technical_details") or {}
        profile_id = str(details.get("workflow_profile") or "")
        if (
            not profile_id.startswith("technical_validation_")
            or profile_id not in WORKFLOW_PROFILES
            or saved.get("status") not in {"Candidate review needed", "Passed"}
        ):
            continue
        result = details.get("result") or {}
        produced_commit = (result.get("provenance") or {}).get("git_commit")
        applicability = investigator_validation.result_applicability(
            result_id=str(saved.get("result_id") or ""),
            workflow_profile=profile_id,
            produced_commit=produced_commit,
        )
        saved["applicability"] = applicability
        saved["current_evidence"] = applicability["current_evidence"]


class SyntheticRunPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clock_mode: str = Field(default="10x", max_length=50)
    run_slot: int = Field(default=1, ge=1, le=24)
    seed: int = Field(default=20260716, ge=0, le=2**63 - 1)
    workspace_id: str | None = Field(default=None, max_length=200)


class SyntheticCampaignPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clock_mode: str = Field(default="10x", max_length=50)
    seed: int = Field(default=20260716, ge=0, le=2**63 - 1)
    workspace_id: str | None = Field(default=None, max_length=200)


class SyntheticFailurePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario_ids: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=lambda: ["all"], max_length=100)
    workspace_id: str | None = Field(default=None, max_length=200)


class PreserveWorkspacePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preserved: bool


class CytonAuxProbePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str = Field(default="all", max_length=200)
    serial_port: str | None = Field(default=None, max_length=4096)
    daisy_attached: bool = False
    sd_enabled: bool = False
    sd_source_by_case: dict[str, str] = Field(default_factory=dict)


class CytonSDProductionContractPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    daisy_attached: bool = False
    microsd_inserted: bool = False
    safe_supply: bool = False
    dongle_connected: bool = False


class TechnicalWorkflowStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_confirmed: bool = False
    daisy_attached: bool = False
    sd_ready: bool = False
    input_confirmed: bool = False


TIMING_PROFILE = "technical_validation_cyton_daisy_timing.v1"


def with_expected_sd_filename(workflow, collector):
    """Step 3b (T-450): add the card file name the board reported to an ``awaiting_sd``
    timing check, read only, from the same source Recheck uses
    (``CytonDaisyTimingCollector.expected_sd_filename``). Every route that carries the
    state (status, list, Diagnostics summary) passes through here, so the page shows
    the name whichever route supplied the state. The name is saved at the SD close,
    which comes after the state turned ``awaiting_sd``; until then it is ``None``.
    Any other workflow, or no collector, is returned unchanged.
    """

    if (
        collector is None
        or not isinstance(workflow, dict)
        or workflow.get("workflow_profile") != TIMING_PROFILE
        or workflow.get("status") != "awaiting_sd"
        or not workflow.get("workflow_id")
    ):
        return workflow
    return {**workflow, "expected_sd_filename": collector.expected_sd_filename(str(workflow["workflow_id"]))}


def _main_readiness(state) -> dict:
    eeg = state.eeg_device.state.to_dict()
    vr = state.vr_device.state.to_dict()
    authority = MainExperimentAuthority(
        study_state=state.experiment1_study_state,
        frozen_allocation=state.frozen_allocation,
        attempt_registry=state.attempt_registry,
        investigator_validation=state.investigator_validation,
        boundary_base_dir=getattr(getattr(state, "protocols", None), "base_dir", None),
    ).status(
        eeg_source=eeg["active_source"],
        quest_source=vr["active_source"],
        # (Opus) this is the read-only
        # diagnostics catalog -- no `bfm` is in scope here and no admission
        # decision is made from this payload, so there is no live device
        # snapshot to compare a record's device_identity against. Passed
        # explicitly (rather than left to the default) so this call site is
        # not silently missed by a future AST sweep for `live_identity`.
        live_identity=None,
    )
    return {
        **authority,
        "real_eeg_status": eeg,
        "real_quest_status": vr,
        "selectable": authority["start_allowed"],
    }


# S1 (T-457): the fields the Preparation page's Main readiness card renders
# (static/modules/features/diagnostics_testing.js renderReadiness). The card's own
# route returns only these, read from the same authority (``_main_readiness``) as
# the catalog's ``main_experiment_readiness``: same answer, a small reply.
MAIN_READINESS_CARD_FIELDS = (
    "start_allowed",
    "selectable",
    "blocking_reasons",
    "study_phase",
    "current_slot",
    "accepted_runs",
    "planned_run_count",
    "reversal_pair",
    "threshold_authority",
    "impedance_measurement_method",
    "phantom_contact_policy",
    "collection_lock",
    "analysis_lock",
)


def main_readiness_card(readiness: dict) -> dict:
    """The card's projection of ``_main_readiness``: a subset, values unchanged."""

    return {key: readiness[key] for key in MAIN_READINESS_CARD_FIELDS if key in readiness}


def json_response_off_loop(payload) -> Response:
    """Encode ``payload`` exactly as FastAPI would (``jsonable_encoder`` then
    ``JSONResponse``) -- called on a worker thread, so a large reply's encoding
    never holds the event loop."""

    return Response(
        content=JSONResponse(content=jsonable_encoder(payload)).body,
        media_type="application/json",
    )


# Sealed synthetic reports are ordinary report.html pages, which embed their
# figures as data:image/png rasters inside inline SVG: allow data: images only,
# matching the page's own meta policy (eeg/reports/html.py). The diagnostic
# test-report pages below embed no image and keep img-src 'none'.
SEALED_REPORT_CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "img-src data:; object-src 'none'; frame-ancestors 'self'"
)


def register_testing_routes(app, state) -> None:
    from eeg.readiness import hardware_validation_readiness

    cyton_sd_contract_service = getattr(state, "cyton_sd_production_contract", None)

    def cyton_sd_contract_status_value() -> dict:
        if cyton_sd_contract_service is None:
            return {
                "schema_version": "cyton_sd_production_contract_status.v1",
                "status": "NOT_RUN",
                "real_hardware_required": True,
                "quest_required": False,
                "main_slot_consumed": False,
                "history": [],
            }
        return cyton_sd_contract_service.status()

    def diagnostic_report_response(content: str) -> Response:
        return Response(
            content=content.encode("utf-8"),
            media_type="text/html",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
                    "img-src 'none'; object-src 'none'; base-uri 'none'; "
                    "form-action 'none'; frame-ancestors 'self'"
                ),
            },
        )

    def active_diagnostic_workflow() -> dict | None:
        synthetic = state.testing_campaigns.active_workflow()
        if synthetic is not None:
            return synthetic
        sd_contract = cyton_sd_contract_status_value()
        if sd_contract.get("status") in {
            "PREFLIGHT", "RUNNING", "SAFE_STOPPING", "AWAITING_SD_UPLOAD",
            "VALIDATING_RAW_SD", "VALIDATING_PRODUCTION_PATH",
        }:
            return {
                "kind": "cyton_sd_production_contract",
                "workflow_profile": "cyton_sd_production_contract_real_hardware.v1",
                "title": "Cyton+Daisy SD Production Contract — Real Hardware",
                "status": sd_contract.get("status"),
            }
        aux = state.cyton_aux_probe.status()
        if aux.get("status") in {"queued", "running", "stopping"}:
            return {
                "kind": "cyton_aux",
                "workflow_profile": "cyton_aux_clock_marker_probe.v1",
                "title": "Board Clock & Marker Check",
                "status": aux.get("status"),
            }
        for workflow in reversed(state.technical_validation_workflows.list()):
            if workflow.get("status") in {"queued", "running"}:
                profile_id = str(workflow.get("workflow_profile") or "")
                profile = WORKFLOW_PROFILES.get(profile_id) or {}
                return {
                    "kind": "technical_validation",
                    "workflow_id": workflow.get("workflow_id"),
                    "workflow_profile": profile_id,
                    "title": profile.get("operator_title") or profile.get("title") or "Hardware quality check",
                    "status": workflow.get("status"),
                    "active_stage": workflow.get("active_step"),
                }
        # pm235: the separate 10-minute clock-timing information recording holds the
        # same one diagnostic slot while it records (one board, one Run at a time).
        information_store = getattr(state, "clock_timing_information_workflows", None)
        for workflow in reversed(information_store.list() if information_store is not None else []):
            if workflow.get("status") in {"queued", "running"}:
                return {
                    "kind": "clock_timing_information",
                    "workflow_id": workflow.get("workflow_id"),
                    "workflow_profile": workflow.get("workflow_profile"),
                    "title": "10-minute clock-timing information recording",
                    "status": workflow.get("status"),
                    "active_stage": workflow.get("active_step"),
                }
        return None

    def assert_diagnostic_slot_available() -> None:
        active = active_diagnostic_workflow()
        if active is not None:
            raise TestingWorkspaceError(
                f"{active['title']} is already {active['status']}. Wait for it to "
                "finish or stop it before starting another Diagnostics test."
            )

    async def current_hardware_requirements(payload: TechnicalWorkflowStartPayload) -> dict:
        eeg = state.eeg_device.state.to_dict()
        vr = state.vr_device.state.to_dict()
        try:
            adb = await asyncio.to_thread(state.quest.adb_status)
        except Exception:
            adb = {"authorized": False}
        return {
            "real_eeg": eeg.get("active_source") == "hardware",
            "daisy": payload.daisy_attached,
            "sd": payload.sd_ready,
            "real_quest": vr.get("active_source") == "hardware",
            "adb": bool(adb.get("authorized")),
            "dummy_load": payload.input_confirmed,
            "phantom": payload.input_confirmed,
            "clock": "1x",
            "eeg_identity": eeg.get("hardware_identifier"),
            "quest_identity": vr.get("hardware_identifier"),
        }

    async def launch_technical_recording(workflow: dict) -> dict:
        mismatch = frozen_mismatch_refusal(state, AcquisitionPurpose.TECHNICAL_VALIDATION, "a technical recording")
        if mismatch is not None:
            return state.technical_validation_workflows.mark_start_blocked(
                workflow["workflow_id"], json.loads(mismatch.body.decode("utf-8"))["error"]
            )
        try:
            state.acquisition_purpose.select("TECHNICAL_VALIDATION")
            if workflow.get("workflow_profile") == "technical_validation_cyton_daisy_timing.v1":
                return state.cyton_daisy_timing_collector.start(workflow["workflow_id"])
            # P5: the generic protocol-recording branch served only the
            # deleted dry and phantom-reversal workflows; P6 deleted the
            # retired refresh-settling collector (Workflow 5). No other profile
            # records through here, so an unknown one is refused, not started.
            raise TechnicalWorkflowError("unknown guided technical-validation workflow")
        except (RuntimeError, ValueError, TechnicalWorkflowError) as exc:
            return state.technical_validation_workflows.mark_start_blocked(
                workflow["workflow_id"], str(exc)
            )

    # S1 (T-457), rig smoke 2026-11-27: built on the event loop, this catalog (the
    # Main readiness authority, every saved result, a reply of ~690 KB on the rig) held
    # the loop 2.6-4.8 s during Connect; the EEG stream reader could not poll the board
    # and the stream-loss watchdog latched. The same read-only build, and its JSON
    # encoding, now run on one dedicated worker thread with single-flight (the pattern
    # of GET /api/pre-run-validation): overlapping requests share a build that has not
    # started yet, so at most one runs and one waits. Every call below is a read: the
    # board's ``configuration_status`` and the services take their own threading locks;
    # ``testing_campaigns.active_workflow`` only asks a task ``done()``.
    @app.get("/api/diagnostics/testing")
    async def testing_catalog():
        return await testing_catalog_evaluation("catalog")

    @app.get("/api/diagnostics/main-readiness")
    async def main_readiness_card_route():
        """S1 (T-457): the Preparation page's Main readiness card -- only what it
        renders, from the same authority as the catalog, evaluated off the loop."""

        return await main_readiness_evaluation("main")

    def _main_readiness_card_sync(_key: str) -> Response:
        return json_response_off_loop({
            "schema_version": "main_readiness_card.v1",
            "main_experiment_readiness": main_readiness_card(_main_readiness(state)),
            "tv_mode": tv_mode.enabled(),  # pm224
        })

    def _testing_catalog_sync(_key: str) -> Response:
        return json_response_off_loop(_testing_catalog_payload())

    def _testing_catalog_payload() -> dict:
        base_catalog = state.testing_campaigns.catalog()
        eeg = state.eeg_device.state.to_dict()
        vr = state.vr_device.state.to_dict()
        aux_probe = state.cyton_aux_probe.status()
        cyton_sd_contract = cyton_sd_contract_status_value()
        main_readiness = _main_readiness(state)
        hardware_readiness = hardware_validation_readiness(state.investigator_validation)
        collector = getattr(state, "cyton_daisy_timing_collector", None)
        technical_workflows = [
            with_expected_sd_filename(workflow, collector)
            for workflow in state.technical_validation_workflows.list()
        ]
        active_workflow = active_diagnostic_workflow()
        availability = workflow_availability(eeg, vr)
        saved_results = saved_diagnostic_results(
            base_catalog.get("workspaces") or [], aux_probe,
            technical_workflows=technical_workflows,
        )
        attach_result_applicability(saved_results, state.investigator_validation)
        failure_checklist = failure_scenario_checklist(base_catalog.get("workspaces") or [])
        return {
            **base_catalog,
            "active_workflow": active_workflow,
            "workflow_start_allowed": active_workflow is None,
            "device_state": state.device_state_payload(),
            "workflow_availability": availability,
            "operator_overview": {
                "software_status": hardware_readiness.get("status", "validation required"),
                "equipment": equipment_summary(
                    eeg, vr, aux_probe, technical_workflows=technical_workflows
                ),
                "study_phase": main_readiness.get("study_phase"),
                "operational_threshold_status": (
                    "Approved"
                    if isinstance(main_readiness.get("threshold_authority"), dict)
                    else "Approval required"
                ),
                "phantom_contact_policy_status": (
                    (main_readiness.get("phantom_contact_policy") or {}).get("status")
                    if isinstance(main_readiness.get("phantom_contact_policy"), dict)
                    else "absent"
                ),
                "main_experiment_status": (
                    "Prerequisites complete"
                    if main_readiness.get("start_allowed")
                    else "Blocked"
                ),
                "recommended_action": recommended_action(
                    eeg, vr, main_readiness, technical_workflows=technical_workflows
                ),
            },
            "saved_results": saved_results,
            "failure_scenario_checklist": failure_checklist,
            "diagnostic_completion_checklist": diagnostic_completion_checklist(
                saved_results, failure_checklist, availability
            ),
            "system_inventory": system_inventory_snapshot(
                eeg=eeg,
                vr=vr,
                aux_probe=aux_probe,
                adb_status=state.vr_device.last_adb_status,
                board_status=state.bfm.configuration_status(),
            ),
            "technical_workflows": technical_workflows,
            # W: the phantom-contact card states the policy record's own
            # lifecycle with no run started, so the catalog carries the active
            # authority's projection. Without it the panel could only read a
            # lifecycle out of a started workflow's state and showed "Policy
            # unavailable" on a host where no phantom workflow had ever run.
            "phantom_contact_policy": active_phantom_policy_projection(),
            "technical_validation": {
                "clock_mode": "1x",
                "scientific_output_allowed": False,
                "qc_only_forever": True,
                "visible_fields": [
                    "device and firmware identities",
                    "packet and row continuity",
                    "impedance and rail status",
                    "marker transport",
                    "synchronization anchors",
                    "effective SD rate",
                    "live-stream loss rate",
                    "alignment residuals",
                    "refresh verification",
                    "screenshots",
                    "boundary durations",
                    "file preservation",
                    "sealing and reuse",
                    "pass/fail reasons",
                ],
                "scientific_fields": [],
            },
            "cyton_aux_probe": aux_probe,
            "cyton_sd_production_contract": cyton_sd_contract,
            "hardware_validation_readiness": hardware_readiness,
            "investigator_validation": {
                **state.investigator_validation.snapshot(),
                "software_applicability": hardware_readiness["software_applicability"],
            },
            "main_experiment_readiness": main_readiness,
        }

    testing_catalog_evaluation = _SingleFlightEvaluation(_testing_catalog_sync)
    main_readiness_evaluation = _SingleFlightEvaluation(_main_readiness_card_sync)

    @app.get("/api/diagnostics/testing/technical-workflows")
    async def technical_workflow_list():
        collector = getattr(state, "cyton_daisy_timing_collector", None)
        return {"workflows": [
            with_expected_sd_filename(workflow, collector)
            for workflow in state.technical_validation_workflows.list()
        ]}

    @app.post("/api/diagnostics/testing/technical-workflows/{profile_id}")
    async def start_technical_workflow(profile_id: str, payload: TechnicalWorkflowStartPayload):
        try:
            # (software) refuse a retired or unknown profile
            # before the hardware/ADB probe below runs. P6: the retired
            # refresh-settling workflow (Workflow 5) is refused here too.
            if profile_id != "technical_validation_cyton_daisy_timing.v1":
                raise TechnicalWorkflowError("unknown guided technical-validation workflow")
            assert_diagnostic_slot_available()
            equipment = await current_hardware_requirements(payload)
            # The hardware probe above yields to the event loop. Re-check before
            # creating a persisted workflow so concurrent Starts cannot both pass.
            assert_diagnostic_slot_available()
            state.cyton_daisy_timing_collector.assert_available()
            workflow = state.technical_validation_workflows.begin(
                profile_id,
                equipment=equipment,
                operator_confirmed=payload.operator_confirmed,
                input_confirmed=payload.input_confirmed,
            )
            result = await launch_technical_recording(workflow)
            if result.get("status") == "blocked":
                return JSONResponse(
                    status_code=409,
                    content={**result, "error": (result.get("blocking_reasons") or ["Recording start was blocked"])[0]},
                )
            return result
        except (TechnicalWorkflowError, TestingWorkspaceError, RuntimeError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), "status": "blocked"})

    @app.get("/api/diagnostics/testing/technical-workflows/{workflow_id}")
    async def technical_workflow_status(workflow_id: str):
        try:
            workflow = state.technical_validation_workflows.status(workflow_id)
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        # read only: the card file the board named, for the 3b "awaiting SD" steps
        return with_expected_sd_filename(workflow, getattr(state, "cyton_daisy_timing_collector", None))

    @app.post("/api/diagnostics/testing/technical-workflows/{workflow_id}/stop")
    async def stop_technical_workflow(workflow_id: str):
        try:
            workflow = state.technical_validation_workflows.status(workflow_id)
            if workflow.get("workflow_profile") == "technical_validation_cyton_daisy_timing.v1":
                return await state.cyton_daisy_timing_collector.request_stop(workflow_id)
            # (software) the generic stop branch served only the
            # deleted dry and phantom-reversal workflows; a saved record of those,
            # or of the retired refresh-settling workflow (P6), is history and is
            # never rewritten or stopped.
            raise TechnicalWorkflowError("this saved workflow has no stop")
        except (TechnicalWorkflowError, RuntimeError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/technical-workflows/{workflow_id}/sd/recheck")
    async def recheck_technical_workflow_sd(workflow_id: str):
        try:
            workflow = state.technical_validation_workflows.status(workflow_id)
            if workflow.get("workflow_profile") == "technical_validation_cyton_daisy_timing.v1":
                # Preparation 3b (pm203): scan the drop folder for this check's own card
                # file, attach only that file to only this Run, then recheck -- on a worker
                # thread, so reading a large card file never holds the event loop.
                return await run_in_threadpool(
                    state.cyton_daisy_timing_collector.scan_and_recheck_sd, workflow_id
                )
            raise TechnicalWorkflowError("this saved workflow has no matched-SD continuation")
        except (TechnicalWorkflowError, RuntimeError, ValueError, FileExistsError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), "status": "blocked"})

    # ---------------------------------------------------------------- pm235
    # The separate 10-minute clock-timing INFORMATION recording (after step 3b). Its own
    # routes, its own store; the 25-second check's routes above are unchanged. Every
    # route here reads or writes only the recording's small state file on the loop;
    # Recheck (card scan, card fit) runs on a worker thread.
    def _information_collector():
        return getattr(state, "clock_timing_information_collector", None)

    def _information_unavailable() -> JSONResponse:
        return JSONResponse(status_code=503, content={
            "error": "The clock-timing information recording is unavailable on this server.",
            "reason_code": "clock_timing_information_unavailable", "status": "blocked",
        })

    @app.get("/api/diagnostics/testing/clock-timing-information")
    async def clock_timing_information_latest():
        from eeg.testing.clock_timing_information import (
            MARKER_SPACING_S, PROFILE, RECORDING_DURATION_S, marker_offsets_s,
        )

        collector = _information_collector()
        if collector is None:
            return _information_unavailable()
        latest = state.clock_timing_information_workflows.latest()
        return {
            "workflow_profile": PROFILE,
            "duration_s": RECORDING_DURATION_S,
            "marker_spacing_s": MARKER_SPACING_S,
            "markers_planned": len(marker_offsets_s()),
            "latest": collector.status_with_filename(latest["workflow_id"]) if latest else None,
        }

    @app.post("/api/diagnostics/testing/clock-timing-information")
    async def clock_timing_information_start(payload: TechnicalWorkflowStartPayload):
        collector = _information_collector()
        if collector is None:
            return _information_unavailable()
        try:
            assert_diagnostic_slot_available()
            equipment = await current_hardware_requirements(payload)
            # the probe above yields to the loop: re-check before creating the record
            assert_diagnostic_slot_available()
            collector.assert_available()
            if getattr(state.protocols, "active_run", None) is not None:
                raise TechnicalWorkflowError("A recording is already running; wait for it to finish")
            workflow = state.clock_timing_information_workflows.begin(
                equipment=equipment,
                operator_confirmed=payload.operator_confirmed,
                input_confirmed=payload.input_confirmed,
            )
        except (TechnicalWorkflowError, TestingWorkspaceError, RuntimeError) as exc:
            return JSONResponse(status_code=409, content={
                "error": str(exc), "status": "blocked", "reason_code": "clock_timing_information_refused",
            })
        mismatch = frozen_mismatch_refusal(state, AcquisitionPurpose.TECHNICAL_VALIDATION, "a technical recording")
        if mismatch is not None:
            blocked = state.clock_timing_information_workflows.mark_start_blocked(
                workflow["workflow_id"], json.loads(mismatch.body.decode("utf-8"))["error"]
            )
            return JSONResponse(status_code=409, content={
                **blocked, "error": blocked["blocking_reasons"][0],
                "reason_code": "clock_timing_information_refused",
            })
        try:
            state.acquisition_purpose.select("TECHNICAL_VALIDATION")
            return collector.start(workflow["workflow_id"])
        except (RuntimeError, ValueError, TechnicalWorkflowError) as exc:
            blocked = state.clock_timing_information_workflows.mark_start_blocked(workflow["workflow_id"], str(exc))
            return JSONResponse(status_code=409, content={
                **blocked, "error": str(exc), "reason_code": "clock_timing_information_refused",
            })

    @app.get("/api/diagnostics/testing/clock-timing-information/{workflow_id}")
    async def clock_timing_information_status(workflow_id: str):
        collector = _information_collector()
        if collector is None:
            return _information_unavailable()
        try:
            return collector.status_with_filename(workflow_id)
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc), "reason_code": "clock_timing_information_not_found"})

    @app.post("/api/diagnostics/testing/clock-timing-information/{workflow_id}/stop")
    async def clock_timing_information_stop(workflow_id: str):
        collector = _information_collector()
        if collector is None:
            return _information_unavailable()
        try:
            state.clock_timing_information_workflows.status(workflow_id)
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc), "reason_code": "clock_timing_information_not_found"})
        return await collector.request_stop(workflow_id)

    @app.post("/api/diagnostics/testing/clock-timing-information/{workflow_id}/sd/recheck")
    async def clock_timing_information_recheck(workflow_id: str):
        collector = _information_collector()
        if collector is None:
            return _information_unavailable()
        try:
            state.clock_timing_information_workflows.status(workflow_id)
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc), "reason_code": "clock_timing_information_not_found"})
        try:
            return await run_in_threadpool(collector.scan_and_recheck_sd, workflow_id)
        except (TechnicalWorkflowError, RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), "status": "blocked",
                                                          "reason_code": "clock_timing_information_refused"})

    @app.get("/api/diagnostics/testing/technical-workflows/{workflow_id}/report")
    async def technical_workflow_report(workflow_id: str):
        try:
            workflow = state.technical_validation_workflows.status(workflow_id)
            projected = saved_diagnostic_results(
                [], {}, technical_workflows=[workflow]
            )
            if not projected:
                return JSONResponse(
                    status_code=404,
                    content={"error": "no QC-only report is available"},
                )
            return diagnostic_report_response(
                render_diagnostic_test_report(
                    str(workflow.get("workflow_profile") or ""),
                    workflow,
                    projected[0],
                )
            )
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.get("/api/diagnostics/testing/technical-workflows/{workflow_id}/report/raw")
    async def technical_workflow_raw_report(workflow_id: str):
        try:
            workflow = state.technical_validation_workflows.status(workflow_id)
            publication = workflow.get("publication") or {}
            raw_path = publication.get("path")
            if not raw_path:
                return JSONResponse(status_code=404, content={"error": "no QC-only report is available"})
            publication_path = Path(str(raw_path)).resolve(strict=False)
            allowed_roots = (
                (state.technical_validation_workflows._path(workflow_id) / "publications").resolve(strict=False),
                (state.technical_validation_workflows.data_root / "technical_validation_qc").resolve(strict=False),
            )
            if not any(publication_path == root or root in publication_path.parents for root in allowed_roots):
                return JSONResponse(status_code=409, content={"error": "QC-only report path failed containment"})
            report_path = next(
                (
                    publication_path / name
                    for name in (
                        "refresh_settling_report.md",
                        "qc_report.md",
                        "technical_validation_qc_report.md",
                    )
                    if (publication_path / name).is_file()
                ),
                None,
            )
            if report_path is None:
                return JSONResponse(status_code=404, content={"error": "no QC-only report is available"})
            return Response(report_path.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")
        except TechnicalWorkflowError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.get("/api/diagnostics/testing/cyton-aux-probe")
    async def cyton_aux_probe_status():
        return state.cyton_aux_probe.status()

    @app.get("/api/diagnostics/testing/cyton-sd-production-contract")
    async def cyton_sd_production_contract_status():
        return cyton_sd_contract_status_value()

    @app.post("/api/diagnostics/testing/cyton-sd-production-contract")
    async def start_cyton_sd_production_contract(payload: CytonSDProductionContractPayload):
        try:
            if cyton_sd_contract_service is None:
                raise RuntimeError("Cyton SD production-contract service is unavailable")
            assert_diagnostic_slot_available()
            if getattr(state.protocols, "active_run", None) is not None:
                raise TestingWorkspaceError("Main or another acquisition Run is active")
            return await cyton_sd_contract_service.start(payload.model_dump())
        except (RuntimeError, ValueError, TestingWorkspaceError) as exc:
            current = cyton_sd_contract_status_value()
            return JSONResponse(status_code=409, content={
                "error": str(exc),
                "status": "blocked",
                "current_validation": current,
                "current_validation_status": current.get("status"),
            })

    @app.post("/api/diagnostics/testing/cyton-sd-production-contract/stop")
    async def stop_cyton_sd_production_contract():
        if cyton_sd_contract_service is None:
            return JSONResponse(status_code=503, content={"error": "service unavailable"})
        return await cyton_sd_contract_service.stop()

    @app.put("/api/diagnostics/testing/cyton-sd-production-contract/sd-source")
    async def upload_cyton_sd_production_contract_source(request: Request):
        filename = request.headers.get("X-OpenBCI-Filename", "")
        declared = request.headers.get("content-length")
        if declared and int(declared) > 64 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"error": "SD source exceeds 64 MiB"})
        raw = await request.body()
        try:
            if cyton_sd_contract_service is None:
                raise RuntimeError("Cyton SD production-contract service is unavailable")
            return await cyton_sd_contract_service.upload(filename, raw)
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/diagnostics/testing/cyton-sd-production-contract/evidence")
    async def download_cyton_sd_production_contract_evidence():
        status = cyton_sd_contract_status_value()
        result = status.get("result")
        if not result:
            return JSONResponse(status_code=404, content={"error": "QC evidence is not available"})
        return Response(
            content=canonical_json_bytes(result),
            media_type="application/json",
            headers={
                "Content-Disposition":
                    "attachment; filename=cyton_sd_production_contract_validation.v1.json"
            },
        )

    @app.post("/api/diagnostics/testing/cyton-aux-probe")
    async def start_cyton_aux_probe(payload: CytonAuxProbePayload):
        try:
            assert_diagnostic_slot_available()
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), "status": "blocked"})
        if bool(getattr(state.bfm, "_impedance_running", False)):
            blocked = state.cyton_aux_probe.mark_blocked(
                "the AUX probe is blocked during an impedance transaction"
            )
            return JSONResponse(
                status_code=409,
                content={**blocked, "error": blocked["failure_reasons"][0]},
            )
        if bool(getattr(state.bfm, "recovery_required", False)):
            blocked = state.cyton_aux_probe.mark_blocked(
                "board configuration recovery is required before the AUX probe"
            )
            return JSONResponse(
                status_code=409,
                content={**blocked, "error": blocked["failure_reasons"][0]},
            )
        device = state.eeg_device.state.to_dict()
        if device.get("selected_mode") != "real" or device.get("active_source") == "emulator":
            blocked = state.cyton_aux_probe.mark_blocked(
                "select Real EEG hardware before starting the stock-firmware AUX probe"
            )
            return JSONResponse(
                status_code=409,
                content={**blocked, "error": blocked["failure_reasons"][0]},
            )
        if bool(getattr(state.bfm, "is_streaming", False)):
            blocked = state.cyton_aux_probe.mark_blocked(
                "stop the BrainFlow stream before opening the raw serial probe"
            )
            return JSONResponse(
                status_code=409,
                content={**blocked, "error": blocked["failure_reasons"][0]},
            )
        serial_port = payload.serial_port or device.get("hardware_identifier")
        if not serial_port:
            blocked = state.cyton_aux_probe.mark_blocked("no real OpenBCI serial port is available")
            return JSONResponse(
                status_code=409,
                content={**blocked, "error": blocked["failure_reasons"][0]},
            )
        if payload.case_id == "all":
            cases = tuple(ProbeCase) if payload.daisy_attached else tuple(case for case in ProbeCase if case is not ProbeCase.H_DAISY_PARITY)
        else:
            try:
                cases = (ProbeCase(payload.case_id.upper()),)
            except ValueError:
                return JSONResponse(status_code=422, content={"error": "case_id must be all or A through H"})
        if ProbeCase.H_DAISY_PARITY in cases and not payload.daisy_attached:
            return JSONResponse(status_code=409, content={"error": "Case H requires Daisy attached"})
        try:
            queued = state.cyton_aux_probe.begin(
                case_id=payload.case_id,
                serial_port=str(serial_port),
                daisy_attached=payload.daisy_attached,
                sd_enabled=payload.sd_enabled,
            )
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        identity = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        output_root = state.cyton_aux_probe.root / identity

        async def execute() -> None:
            state.cyton_aux_probe.running()
            try:
                record, publication = await asyncio.to_thread(
                    run_probe_matrix,
                    adapter=StockCytonSerialProbeAdapter(str(serial_port)),
                    output_root=output_root,
                    cases=cases,
                    policy=ProbePolicy(),
                    daisy_attached=payload.daisy_attached,
                    sd_enabled=payload.sd_enabled,
                    sd_source_by_case=payload.sd_source_by_case,
                    evidence_origin="real_hardware",
                    stop_requested=state.cyton_aux_probe.stop_requested,
                )
                state.cyton_aux_probe.complete(record, publication)
            except Exception as exc:
                state.cyton_aux_probe.fail(str(exc))

        state.cyton_aux_probe._task = asyncio.create_task(execute(), name=f"cyton-aux-probe-{identity}")
        return queued

    @app.post("/api/diagnostics/testing/cyton-aux-probe/stop")
    async def stop_cyton_aux_probe():
        return state.cyton_aux_probe.request_stop()

    @app.get("/api/diagnostics/testing/cyton-aux-probe/evidence")
    async def download_cyton_aux_probe_evidence():
        status = state.cyton_aux_probe.status()
        record = status.get("capability_record")
        if not record:
            return JSONResponse(status_code=404, content={"error": "sealed AUX probe evidence is not available"})
        return Response(
            content=canonical_json_bytes(record),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=cyton_aux_clock_marker_capability.v1.json"},
        )

    @app.get(
        "/api/diagnostics/testing/cyton-aux-probe/report",
        include_in_schema=False,
    )
    async def open_cyton_aux_probe_report():
        status = state.cyton_aux_probe.status()
        projected = saved_diagnostic_results([], status)
        if not projected:
            return JSONResponse(
                status_code=404,
                content={"error": "Board check report is unavailable"},
            )
        return diagnostic_report_response(
            render_diagnostic_test_report(
                "cyton_aux_clock_marker_probe.v1", status, projected[0]
            )
        )

    @app.post("/api/diagnostics/testing/synthetic-runs")
    async def start_synthetic_run(payload: SyntheticRunPayload):
        try:
            assert_diagnostic_slot_available()
            config = TestingWorkflowConfig(
                clock_mode=ClockMode(payload.clock_mode),
                run_slot=payload.run_slot,
                seed=payload.seed,
                workspace_id=payload.workspace_id,
            )
            return await state.testing_campaigns.start_single_run(config)
        except (ValueError, TestingWorkspaceError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/synthetic-campaigns")
    async def start_synthetic_campaign(payload: SyntheticCampaignPayload):
        try:
            assert_diagnostic_slot_available()
            config = TestingWorkflowConfig(
                profile_id="synthetic_full_campaign.v1",
                clock_mode=ClockMode(payload.clock_mode),
                run_slot=1,
                seed=payload.seed,
                workspace_id=payload.workspace_id,
            )
            return await state.testing_campaigns.start_full_campaign(config)
        except (ValueError, TestingWorkspaceError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/synthetic-failures")
    async def start_synthetic_failures(payload: SyntheticFailurePayload):
        from eeg import main_test_mode

        if main_test_mode.current().enabled:
            # eeg-review E6: the scenarios run pytest in the repository, outside the Main test root.
            return JSONResponse(status_code=409, content={
                "reason_code": "main_test_mode_refused",
                "error": "MAIN TEST MODE: the Diagnostics synthetic failure scenarios run in the repository "
                         "and are never run in test mode. Nothing was started.",
            })
        try:
            assert_diagnostic_slot_available()
            return await state.testing_campaigns.start_failure_scenarios(
                payload.scenario_ids,
                workspace_id=payload.workspace_id,
            )
        except (ValueError, TestingWorkspaceError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/workspaces/{workspace_id}/create-milestone")
    async def create_synthetic_milestone(workspace_id: str):
        try:
            return await state.testing_campaigns.create_milestone(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/diagnostics/testing/workspaces/{workspace_id}/verify-milestone")
    async def verify_synthetic_milestone(workspace_id: str):
        try:
            return state.testing_campaigns.verify_milestone(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/workspaces/{workspace_id}/pause")
    async def pause_synthetic_campaign(workspace_id: str):
        try:
            return await state.testing_campaigns.pause_after_current_run(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/workspaces/{workspace_id}/resume")
    async def resume_synthetic_campaign(workspace_id: str):
        try:
            return await state.testing_campaigns.resume_full_campaign(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/diagnostics/testing/workspaces/{workspace_id}/cancel")
    async def cancel_synthetic_campaign(workspace_id: str):
        try:
            return await state.testing_campaigns.cancel_now(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/diagnostics/testing/workspaces/{workspace_id}")
    async def testing_workspace_status(workspace_id: str):
        try:
            return state.testing_campaigns.status(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.patch("/api/diagnostics/testing/workspaces/{workspace_id}/preserve")
    async def preserve_testing_workspace(
        workspace_id: str, payload: PreserveWorkspacePayload
    ):
        try:
            return state.testing_campaigns.set_preserved(
                workspace_id, payload.preserved
            )
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.delete("/api/diagnostics/testing/workspaces/{workspace_id}")
    async def delete_testing_workspace(workspace_id: str, confirmation: bool = False):
        try:
            state.testing_campaigns.delete(workspace_id, confirmed=confirmation)
            return {"status": "deleted", "workspace_id": workspace_id}
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get(
        "/api/diagnostics/testing/workspaces/{workspace_id}/test-report",
        include_in_schema=False,
    )
    async def read_testing_detailed_report(workspace_id: str):
        try:
            campaign = state.testing_campaigns.status(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        projected = saved_diagnostic_results([campaign], {})
        if not projected:
            return JSONResponse(
                status_code=404,
                content={"error": "Diagnostic report projection is unavailable"},
            )
        review_ref = (
            (campaign.get("result") or {}).get(
                "synthetic_scientific_review_report"
            ) or {}
        )
        scientific_url = (
            f"/api/diagnostics/testing/workspaces/{workspace_id}/"
            "scientific-report/sealed"
            if review_ref.get("report_id") else None
        )
        workflow_report = (campaign.get("result") or {}).get("report") or {}
        workflow_report_url = (
            f"/api/diagnostics/testing/workspaces/{workspace_id}/report/sealed"
            if workflow_report.get("report_id") else None
        )
        return diagnostic_report_response(
            render_diagnostic_test_report(
                str(campaign.get("workflow_profile") or ""),
                campaign,
                projected[0],
                workflow_report_url=workflow_report_url,
                scientific_report_url=scientific_url,
            )
        )

    @app.post(
        "/api/diagnostics/testing/workspaces/{workspace_id}/scientific-report",
        include_in_schema=False,
    )
    async def generate_testing_scientific_report(workspace_id: str):
        try:
            return await asyncio.to_thread(
                state.testing_campaigns.generate_scientific_review_report,
                workspace_id,
            )
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get(
        "/api/diagnostics/testing/workspaces/{workspace_id}/scientific-report/sealed",
        include_in_schema=False,
    )
    async def read_testing_scientific_report(workspace_id: str):
        try:
            _, path = state.testing_campaigns.scientific_review_report_artifact(
                workspace_id
            )
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        return Response(
            content=path.read_bytes(),
            media_type="text/html",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": SEALED_REPORT_CSP,
            },
        )

    @app.get(
        "/api/diagnostics/testing/workspaces/{workspace_id}/report/sealed",
        include_in_schema=False,
    )
    async def read_testing_sealed_report(workspace_id: str):
        try:
            _, path = state.testing_campaigns.report_artifact(workspace_id)
        except TestingWorkspaceError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        return Response(
            content=path.read_bytes(),
            media_type="text/html",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": SEALED_REPORT_CSP,
            },
        )
