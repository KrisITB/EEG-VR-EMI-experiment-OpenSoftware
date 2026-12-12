"""Persisted backend authority for Diagnostic workflows."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN
from emulators.openbci import EMULATOR_MODEL_VERSION
from eeg.analysis import verify_ordinary_analysis
from eeg.reports import (
    OrdinaryReportConfig,
    generate_ordinary_report,
    get_ordinary_report,
)
from eeg.pipeline_stages import IndependentPipelineStages

from .synthetic_harness import (
    LIVE_SIGNATURE_MISSING_MESSAGE,
    LiveSignatureReader,
    harness_arm_session,
    harness_workdir,
    live_signature_session,
)
from .arm_gate import (
    ArmGateRefused,
    activate_emulators,
    build_standalone_emulator_arm_session,
    require_rehearsal_arm,
)
from .contracts import (
    ClockMode,
    SYNTHETIC_WARNING_FULL,
    TestingWorkflowConfig,
    WORKFLOW_PROFILES,
    public_profile_catalog,
)
from .cleanup import verify_cleanup_plan
from .synthetic_runtime import execute_synthetic_single_run
from .failure_scenarios import (
    execute_failure_scenarios,
    failure_scenario_policy,
    public_failure_scenario_catalog,
)
from .expectations import (
    SYNTHETIC_EXPECTATION_POLICY_ID,
    synthetic_expectation_policy,
    validate_synthetic_campaign,
)

from .permutations import (
    exact_milestone_permutation_policy,
    reduced_test_permutation_policy,
)
from .tiers import (
    create_milestone_validation,
    public_test_tier_catalog,
    verify_milestone_workspace,
)
from .workspace import TestingWorkspaceError, TestingWorkspaceManager
from .storage import (
    StorageCapacityError,
    capacity_check,
    estimate_tier4_storage,
    stage_budget,
)


logger = logging.getLogger("eeg-vr-emi.testing")
BroadcastCallback = Callable[[dict], Awaitable[None]]
SINGLE_RUN_NOMINAL_ESTIMATE_S = 1417.288

# (AUD15-09
# consumer census row 8) the synthetic full-campaign loop below used to
# encode the Main-experiment run count (24), per-run epoch count (96) and
# total epoch count (2304) as independent literals rather than deriving them
# from the one Decision-B-frozen design authority
# (`eeg/contracts/scientific_design.py:EXPERIMENT1_DESIGN`, census row 1's
# named owner). These three names are that derivation -- a future change to
# the frozen constant now changes what this loop uses, by import, not by a
# second hand-typed number that could silently drift from it.
CAMPAIGN_RUN_COUNT = EXPERIMENT1_DESIGN.formal_run_count
CAMPAIGN_EPOCHS_PER_RUN = EXPERIMENT1_DESIGN.epochs_per_run
CAMPAIGN_TOTAL_EPOCHS = EXPERIMENT1_DESIGN.experiment_epoch_count


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _acquisition_purpose_for_arm_manifest(manifest: dict) -> str:
    """Map the frozen Arm manifest's own ``configuration["purpose"]`` to
    this harness's acquisition-purpose classification -- a *consequence* of
    what Arm actually enforced, never an independent parallel value. The campaign/single
    harness only ever requests ``purpose="rehearsal"`` from Arm (see
    ``_require_rehearsal_arm`` below), so ``"PIPELINE_TEST"`` is the only
    acquisition-purpose classification this maps to today -- a manifest
    recording anything else would mean Arm was pressed with a different
    purpose than this harness ever requests, so this fails closed instead
    of silently guessing.
    """
    arm_purpose = (manifest.get("configuration") or {}).get("purpose")
    if arm_purpose != "rehearsal":
        raise TestingWorkspaceError(
            "Unexpected pre-run checks session purpose "
            f"{arm_purpose!r} for a synthetic pipeline-test harness run; "
            "expected 'rehearsal'."
        )
    return "PIPELINE_TEST"


def _single_run_operator_result(result: dict) -> dict:
    """Project the current single-Run ordinary handoff for operators."""

    expected_stages = [
        "generate_synthetic_source",
        "acquire_evidence",
        "finalize_run",
        "extract_run",
        "build_run_features",
    ]
    sample_verification = result.get("sample_contract_verification") or {}
    samples = sample_verification.get("samples_per_epoch") or {}
    samples_verified = (
        sample_verification.get("status") == "pass"
        and int(sample_verification.get("epochs_verified") or 0) == 96
    )
    finalization = result.get("finalization") or {}
    extraction = result.get("run_extraction") or {}
    features = result.get("run_features") or {}
    stages = list(result.get("independent_stage_order") or [])
    checks = [
        {
            "check_id": "complete_96_epoch_run",
            "label": "Complete simulated recording",
            "passed": int(result.get("epoch_count") or 0) == 96,
            "detail": f"{int(result.get('epoch_count') or 0)} of 96 epochs were retained.",
        },
        {
            "check_id": "wireless_sample_contract",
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
            "check_id": "sd_sample_contract",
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
            "check_id": "ordinary_run_finalization",
            "label": "SD matching and ordinary Run finalization",
            "passed": finalization.get("verification_status")
            == "ordinary_run_manifest_and_raw_inventory_verified",
            "detail": str(finalization.get("verification_status") or "not reported").replace("_", " "),
        },
        {
            "check_id": "verified_extraction",
            "label": "Verified Run extraction",
            "passed": bool(
                extraction.get("extraction_id")
                and extraction.get("attempt_id") == result.get("attempt_id")
            ),
            "detail": "An ordinary 96-epoch Run extraction was produced.",
        },
        {
            "check_id": "ordinary_run_features",
            "label": "Ordinary Run-feature handoff",
            "passed": bool(
                features.get("run_feature_id")
                and features.get("attempt_id") == result.get("attempt_id")
            ),
            "detail": "Ordinary Run features consumed the exact ordinary extraction.",
        },
        {
            "check_id": "pipeline_boundaries",
            "label": "Independent pipeline boundaries",
            "passed": stages == expected_stages,
            "detail": f"{len(stages)} of 5 required single-Run software stages completed in order.",
        },
        {
            "check_id": "synthetic_firewall",
            "label": "Synthetic-data safety firewall",
            "passed": result.get("production_eligible") is False and result.get("formal_slot_effect") == "none",
            "detail": "Production eligibility remained disabled and no Main Experiment slot was affected.",
        },
    ]
    return {
        "schema_version": "diagnostics_operator_result.v1",
        "overall_status": "pass" if all(check["passed"] for check in checks) else "needs_attention",
        "checks": checks,
        "what_this_proves": (
            "The isolated synthetic acquisition-to-ordinary-Run-feature path completed and its saved evidence "
            "contracts were verified. Dataset analysis and reporting require the complete 24-Run campaign."
        ),
        "does_not_prove": (
            "This does not test real Cyton, SD-card, Quest, ADB/WebXR, phantom, or empirical EEG performance."
        ),
    }


class TestingCampaignService:
    """Own workflow state; browser and CLI are only command/display clients."""

    def __init__(
        self,
        *,
        workspace_root: str | Path = ".w",
        production_data_root: str | Path = "data",
        broadcaster: BroadcastCallback | None = None,
        recover_interrupted: bool = True,
        cleanup_transaction_root: str | Path = "retained/synthetic_cleanup_transactions",
        storage_disk_usage_provider: Callable[[Path], object] = shutil.disk_usage,
        live_signature_root: str | Path | None = None,
    ) -> None:
        # set (in-backend) => Arm step 6 reads the live signature
        # read-only; unset (CLI) => the throwaway ``synthetic-harness`` approval.
        self._live_signature_reader = (
            LiveSignatureReader(live_signature_root) if live_signature_root is not None else None
        )
        self.workspaces = TestingWorkspaceManager(
            workspace_root, production_data_root=production_data_root
        )
        self._tasks: dict[str, asyncio.Task] = {}
        self._event_tasks: set[asyncio.Task] = set()
        self._instance_id = uuid.uuid4().hex
        self._broadcaster = broadcaster
        self._last_progress_key: dict[str, tuple] = {}
        self._last_progress_at: dict[str, float] = {}
        self._cleanup_transaction_root = Path(cleanup_transaction_root)
        self._storage_disk_usage_provider = storage_disk_usage_provider
        if recover_interrupted:
            self._mark_interrupted_after_restart()

    def _mark_interrupted_after_restart(self) -> None:
        for state in self.workspaces.list():
            if state.get("status") in {"queued", "running"}:
                if self.workspaces.active_campaign_lock(
                    state["workspace_id"],
                    clear_stale=True,
                ) is not None:
                    continue
                state["status"] = "interrupted"
                state["active_stage"] = "restart_recovery_available"
                state.setdefault("warnings", []).append(
                    "Backend restarted; persisted workspace remains available."
                )
                state["updated_at"] = _now()
                self.workspaces.save(state["workspace_id"], state)

    async def _require_rehearsal_arm(self) -> dict:
        """Drive the real Arm sequence (``purpose="rehearsal"``), exactly
        as an operator would, before any synthetic run proceeds. ``eeg.testing`` no
        longer synthesizes a Run without first reaching ``ArmState.ARMED``
        through ``eeg.routes_arm.attempt_arm`` -- the identical Arm-attempt
        implementation ``POST /api/arm`` itself calls.

        Raises ``TestingWorkspaceError``, carrying the exact operator-
        visible Arm refusal text (never paraphrased), if Arm does not
        reach Armed. Returns the frozen session manifest (a plain dict) on
        success.
        """
        # Item 4: everything the private session touches (testing/validation
        # services, contact record, the approval) lives in a throwaway
        # directory removed on exit -- nothing reaches the live ``.w``/``data``.
        with harness_workdir() as work:
            arm_state, arm_bfm = build_standalone_emulator_arm_session(
                runtime_root=work / "w"
            )
            try:
                await activate_emulators(
                    arm_state, contact_record_root=work / "contact_records"
                )
                try:
                    # Arm step 6 is satisfied by the harness's own
                    # emulator-scoped approval (signed ``synthetic-harness``
                    # Main-ineligible), never by anything in the live ``.w``.
                    if self._live_signature_reader is None:
                        session = harness_arm_session(arm_state, work)
                    else:
                        session = live_signature_session(arm_state, work, self._live_signature_reader)
                    with session:
                        if self._live_signature_reader is not None:
                            from eeg.routes_arm import _signed_settling_approval

                            if _signed_settling_approval(arm_state, "rehearsal") is None:
                                raise TestingWorkspaceError(LIVE_SIGNATURE_MISSING_MESSAGE)
                        return require_rehearsal_arm(arm_state, arm_bfm)
                except ArmGateRefused as exc:
                    raise TestingWorkspaceError(str(exc)) from exc
            finally:
                # shut the private AppState down
                # (live synthetic BrainFlow session + stream poll task); the
                # manifest returned above is already a plain dict.
                await arm_state.shutdown()

    @staticmethod
    def _workspace_identity(config: TestingWorkflowConfig) -> str:
        if config.workspace_id:
            return str(config.workspace_id).strip().lower()
        identity = json.dumps(
            {
                "profile_id": config.profile_id,
                "clock_mode": config.clock_mode.value,
                "run_slot": config.run_slot,
                "seed": config.seed,
                "started_ns": time.time_ns(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "synthetic-" + hashlib.sha256(identity).hexdigest()[:16]

    def catalog(self) -> dict:
        active = self.active_workflow()
        return {
            "schema_version": "diagnostics_testing_catalog.v1",
            "profiles": public_profile_catalog(),
            "clock_modes": [mode.value for mode in ClockMode],
            "default_interactive_clock": ClockMode.ACCELERATED_10X.value,
            "synthetic_warning": SYNTHETIC_WARNING_FULL,
            "failure_scenarios": public_failure_scenario_catalog(),
            "failure_scenario_policy": failure_scenario_policy(),
            "test_tiers": public_test_tier_catalog(),
            "permutation_policies": {
                "reduced_test_only": reduced_test_permutation_policy(),
                "exact_milestone": exact_milestone_permutation_policy(),
            },
            "workspaces": self.workspaces.list(),
            "active_workflow": active,
            "workflow_start_allowed": active is None,
        }

    def active_workflow(self) -> dict | None:
        """Return the one synthetic workflow that currently owns execution."""

        for persisted in reversed(self.workspaces.list()):
            workspace_id = str(persisted.get("workspace_id") or "")
            if persisted.get("status") not in {"queued", "running", "stopping"}:
                continue
            task = self._tasks.get(workspace_id)
            active = bool(task and not task.done()) or (
                self.workspaces.active_campaign_lock(workspace_id) is not None
            )
            if not active:
                continue
            profile_id = str(persisted.get("workflow_profile") or "")
            profile = WORKFLOW_PROFILES.get(profile_id) or {}
            return {
                "kind": "synthetic",
                "workspace_id": workspace_id,
                "workflow_profile": profile_id,
                "title": profile.get("operator_title") or profile.get("title") or "Diagnostics test",
                "status": persisted.get("status"),
                "active_stage": persisted.get("active_stage"),
            }
        return None

    async def shutdown(self) -> None:
        """Stop owned workflow tasks and preserve resumable interrupted state."""

        active = {
            workspace_id: task
            for workspace_id, task in self._tasks.items()
            if not task.done()
        }
        for task in active.values():
            task.cancel()
        if active:
            await asyncio.gather(*active.values(), return_exceptions=True)
        for workspace_id in active:
            try:
                state = self.workspaces.load(workspace_id)
            except TestingWorkspaceError:
                continue
            if state.get("status") in {"complete", "failed"}:
                continue
            state.update(
                status="interrupted",
                active_stage="restart_recovery_available",
                updated_at=_now(),
            )
            state.setdefault("warnings", []).append(
                "Backend stopped; persisted workspace remains available."
            )
            self.workspaces.save(workspace_id, state)
        event_tasks = [task for task in self._event_tasks if not task.done()]
        for task in event_tasks:
            task.cancel()
        if event_tasks:
            await asyncio.gather(*event_tasks, return_exceptions=True)

    def assert_no_active_workflow(self) -> None:
        active = self.active_workflow()
        if active is not None:
            raise TestingWorkspaceError(
                f"{active['title']} is already {active['status']}. Wait for it to "
                "finish or stop it before starting another Diagnostics test."
            )

    def status(self, workspace_id: str) -> dict:
        state = self.workspaces.load(workspace_id)
        state["task_active"] = bool(
            workspace_id in self._tasks and not self._tasks[workspace_id].done()
        ) or self.workspaces.active_campaign_lock(workspace_id) is not None
        return state

    async def start_single_run(self, config: TestingWorkflowConfig) -> dict:
        self.assert_no_active_workflow()
        config.validate()
        if config.profile_id != "synthetic_single_run.v1":
            raise ValueError("Use the single-Run synthetic workflow profile")
        workspace_id = self._workspace_identity(config)
        if workspace_id in self._tasks and not self._tasks[workspace_id].done():
            raise TestingWorkspaceError(
                "One campaign is already active in this exact workspace"
            )
        arm_manifest = await self._require_rehearsal_arm()
        acquisition_purpose = _acquisition_purpose_for_arm_manifest(arm_manifest)
        effective = TestingWorkflowConfig(
            profile_id=config.profile_id,
            clock_mode=config.clock_mode,
            run_slot=config.run_slot,
            seed=config.seed,
            workspace_id=workspace_id,
            validation_scope=config.validation_scope,
            vr_spatial_profile=config.vr_spatial_profile,
        )
        initial = {
            "schema_version": "diagnostics_campaign_state.v1",
            "workspace_id": workspace_id,
            "workspace_path": str(self.workspaces.path(workspace_id)),
            "data_root": str(self.workspaces.path(workspace_id) / "data"),
            "status": "queued",
            "purpose": acquisition_purpose,
            "arm_manifest": arm_manifest,
            "workflow_profile": effective.profile_id,
            "eeg_device_mode": "emulator",
            "vr_device_mode": "emulator",
            "emulator_model_version": EMULATOR_MODEL_VERSION,
            "clock_mode": effective.clock_mode.value,
            "nominal_experiment_time_s": 0.0,
            "elapsed_wall_time_s": 0.0,
            "estimated_remaining_wall_time_s": round(
                SINGLE_RUN_NOMINAL_ESTIMATE_S * effective.clock_mode.wall_time_scale, 3
            ),
            "estimated_completion_at": (
                datetime.now(timezone.utc)
                + timedelta(seconds=SINGLE_RUN_NOMINAL_ESTIMATE_S * effective.clock_mode.wall_time_scale)
            ).isoformat(),
            "speed_up_factor": None,
            "production_eligibility": False,
            "formal_slot_effect": "none",
            "validation_scope": effective.validation_scope,
            "active_stage": "queued",
            "run_progress": {"completed": 0, "total": 1},
            "epoch_progress": {"completed": 0, "total": 96},
            "analysis_progress": "pending",
            "report_progress": "pending",
            "warnings": [SYNTHETIC_WARNING_FULL],
            "failures": [],
            "configuration": effective.to_dict(),
            "created_at": _now(),
            "updated_at": _now(),
            "started_at": None,
            "completed_at": None,
            "result": None,
            "preserved": True,
        }
        self.workspaces.create(workspace_id, initial)
        task = asyncio.create_task(
            self._run_single(workspace_id, effective),
            name=f"synthetic-single-{workspace_id}",
        )
        self._tasks[workspace_id] = task
        await self._emit(self.status(workspace_id))
        return self.status(workspace_id)

    async def start_full_campaign(self, config: TestingWorkflowConfig) -> dict:
        self.assert_no_active_workflow()
        config.validate()
        if config.profile_id != "synthetic_full_campaign.v1":
            raise ValueError("Use the full synthetic campaign workflow profile")
        workspace_id = self._workspace_identity(config)
        if workspace_id in self._tasks and not self._tasks[workspace_id].done():
            raise TestingWorkspaceError(
                "One campaign is already active in this exact workspace"
            )
        arm_manifest = await self._require_rehearsal_arm()
        acquisition_purpose = _acquisition_purpose_for_arm_manifest(arm_manifest)
        effective = TestingWorkflowConfig(
            profile_id=config.profile_id,
            clock_mode=config.clock_mode,
            run_slot=1,
            seed=config.seed,
            workspace_id=workspace_id,
            validation_scope=config.validation_scope,
        )
        storage_estimate = estimate_tier4_storage() if effective.validation_scope else None
        storage_preflight = None
        storage_block = None
        if storage_estimate is not None:
            additional, reserve = stage_budget(storage_estimate, "campaign_start")
            try:
                storage_preflight = capacity_check(
                    self.workspaces.root,
                    stage="campaign_start",
                    estimated_additional_bytes=additional,
                    required_safety_reserve_bytes=reserve,
                    disk_usage_provider=self._storage_disk_usage_provider,
                )
            except StorageCapacityError as exc:
                storage_block = exc.check
        initial = {
            "schema_version": "diagnostics_campaign_state.v1",
            "workspace_id": workspace_id,
            "workspace_path": str(self.workspaces.path(workspace_id)),
            "data_root": str(self.workspaces.path(workspace_id) / "data"),
            "status": "blocked" if storage_block else "queued",
            "purpose": acquisition_purpose,
            "arm_manifest": arm_manifest,
            "workflow_profile": effective.profile_id,
            "eeg_device_mode": "emulator",
            "vr_device_mode": "emulator",
            "emulator_model_version": EMULATOR_MODEL_VERSION,
            "clock_mode": effective.clock_mode.value,
            "synthetic_authorization": {
                "schema_version": "synthetic_campaign_authorization.v1",
                "accepted": True,
                "purpose": acquisition_purpose,
                "requires_both_emulators": True,
                "isolated_workspace_required": True,
                "formal_gate_effect": "none",
                "main_experiment_eligibility": False,
                "technical_validation_eligibility": False,
            },
            "expectation_policy_id": SYNTHETIC_EXPECTATION_POLICY_ID,
            "expectation_policy_digest": synthetic_expectation_policy()["policy_digest"],
            "nominal_experiment_time_s": 0.0,
            "elapsed_wall_time_s": 0.0,
            # A full campaign estimate is calibrated after the first complete
            # Run. Within-Run nominal/wall ratios are too noisy because
            # acquisition and publication stages have different costs.
            "estimated_remaining_wall_time_s": None,
            "estimated_completion_at": None,
            "speed_up_factor": None,
            "production_eligibility": False,
            "formal_slot_effect": "none",
            "validation_scope": effective.validation_scope,
            "release_candidate_validation": bool(effective.validation_scope),
            "active_stage": "storage_blocked" if storage_block else "queued",
            "run_progress": {"completed": 0, "total": CAMPAIGN_RUN_COUNT},
            "epoch_progress": {"completed": 0, "total": CAMPAIGN_TOTAL_EPOCHS},
            "analysis_progress": "pending",
            "report_progress": "pending",
            "pause_requested": False,
            "cancel_requested": False,
            "completed_run_results": [],
            "stage_timings_s": {},
            "warnings": [SYNTHETIC_WARNING_FULL],
            "failures": [],
            "configuration": effective.to_dict(),
            "created_at": _now(),
            "updated_at": _now(),
            "started_at": None,
            "completed_at": None,
            "result": None,
            "preserved": True,
            "retention_class": "release_candidate_active" if effective.validation_scope else "diagnostic_preserved",
            "storage_budget": storage_estimate,
            "storage_capacity_last_check": storage_preflight or storage_block,
            "storage_capacity_block": storage_block,
        }
        if storage_block:
            initial["failures"] = [{
                "type": "StorageCapacityError",
                "message": (
                    "Release-candidate storage preflight blocked before acquisition: "
                    f"required {storage_block['total_required_free_bytes']} bytes; "
                    f"available {storage_block['available_bytes']} bytes."
                ),
                "recorded_at": _now(),
            }]
        self.workspaces.create(workspace_id, initial)
        if storage_block:
            await self._emit(self.status(workspace_id))
            return self.status(workspace_id)
        self._launch_campaign(workspace_id, effective)
        await self._emit(self.status(workspace_id))
        return self.status(workspace_id)

    async def start_failure_scenarios(
        self,
        scenario_ids: list[str] | None = None,
        *,
        workspace_id: str | None = None,
    ) -> dict:
        self.assert_no_active_workflow()
        effective = TestingWorkflowConfig(
            profile_id="synthetic_failure_scenarios.v1",
            clock_mode=ClockMode.VIRTUAL,
            run_slot=1,
            seed=20260716,
            workspace_id=workspace_id,
        )
        effective.validate()
        selected = list(scenario_ids or ["all"])
        if "all" in selected and selected != ["all"]:
            raise ValueError(
                "Synthetic failure scenario 'all' cannot be combined with specific scenarios"
            )
        known = {item["scenario_id"] for item in public_failure_scenario_catalog()}
        unknown = sorted(set(selected) - known - {"all"})
        if unknown:
            raise ValueError("Unknown synthetic failure scenario: " + ", ".join(unknown))
        resolved_count = len(known) if not selected or selected == ["all"] else len(set(selected))
        identity = self._workspace_identity(effective)
        initial = {
            "schema_version": "diagnostics_campaign_state.v1",
            "workspace_id": identity,
            "workspace_path": str(self.workspaces.path(identity)),
            "data_root": str(self.workspaces.path(identity) / "data"),
            "status": "queued",
            "purpose": "PIPELINE_TEST",
            "workflow_profile": effective.profile_id,
            "eeg_device_mode": "emulator",
            "vr_device_mode": "emulator",
            "emulator_model_version": EMULATOR_MODEL_VERSION,
            "clock_mode": "virtual",
            "launch_authority": "explicit_diagnostics_api_post.v1",
            "production_eligibility": False,
            "active_stage": "queued",
            "run_progress": {"completed": 0, "total": resolved_count},
            "epoch_progress": {"completed": 0, "total": resolved_count},
            "analysis_progress": "not_applicable",
            "report_progress": "not_applicable",
            "nominal_experiment_time_s": 0.0,
            "elapsed_wall_time_s": 0.0,
            "estimated_remaining_wall_time_s": round(resolved_count * 3.0, 3),
            "estimated_completion_at": (
                datetime.now(timezone.utc) + timedelta(seconds=resolved_count * 3.0)
            ).isoformat(),
            "speed_up_factor": None,
            "warnings": [SYNTHETIC_WARNING_FULL],
            "failures": [],
            "configuration": {
                **effective.to_dict(),
                "scenario_ids": selected,
            },
            "created_at": _now(),
            "started_at": None,
            "updated_at": _now(),
            "completed_at": None,
            "result": None,
            "failure_scenario_partial_results": [],
            "preserved": True,
        }
        self.workspaces.create(identity, initial)
        task = asyncio.create_task(
            self._run_failure_scenarios(identity, selected),
            name=f"synthetic-failures-{identity}",
        )
        self._tasks[identity] = task
        await self._emit(self.status(identity))
        return self.status(identity)

    async def _run_failure_scenarios(
        self, workspace_id: str, scenario_ids: list[str]
    ) -> None:
        started = time.perf_counter()
        state = self.workspaces.load(workspace_id)
        state.update(
            status="running",
            active_stage="failure_scenarios",
            started_at=_now(),
            updated_at=_now(),
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)

        def progress(event: dict) -> None:
            current = self.workspaces.load(workspace_id)
            if current.get("status") in {"stopping", "cancelled"}:
                raise TestingWorkspaceError("Synthetic failure checks were cancelled")
            completed = int(event["completed"])
            total = int(event["total"])
            current.update(
                active_stage=f"failure_scenario:{event['scenario_id']}",
                run_progress={"completed": completed, "total": total},
                epoch_progress={"completed": completed, "total": total},
                elapsed_wall_time_s=round(time.perf_counter() - started, 6),
                updated_at=_now(),
            )
            if event.get("phase") == "completed" and isinstance(event.get("result"), dict):
                partial = list(current.get("failure_scenario_partial_results") or [])
                partial = [
                    item for item in partial
                    if item.get("scenario_id") != event["result"].get("scenario_id")
                ]
                partial.append(event["result"])
                current["failure_scenario_partial_results"] = partial
            elapsed = float(current["elapsed_wall_time_s"])
            remaining = (elapsed / completed) * max(0, total - completed) if completed else total * 3.0
            current["estimated_remaining_wall_time_s"] = round(remaining, 3)
            current["estimated_completion_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=remaining)
            ).isoformat()
            self.workspaces.save(workspace_id, current)

        try:
            report = await asyncio.to_thread(
                execute_failure_scenarios,
                scenario_ids,
                progress=progress,
                temp_root=(
                    self.workspaces.path(workspace_id).parent
                    / ".t"
                    / workspace_id[-8:]
                ),
            )
            report_path = (
                self.workspaces.path(workspace_id)
                / "failure_scenario_report.v1.json"
            )
            atomic_write_json(report_path, report)
            state = self.workspaces.load(workspace_id)
            state.update(
                status="complete" if report["status"] == "pass" else "failed",
                active_stage="complete" if report["status"] == "pass" else "failed",
                run_progress={
                    "completed": report["scenario_count"],
                    "total": report["scenario_count"],
                },
                epoch_progress={
                    "completed": report["scenario_count"],
                    "total": report["scenario_count"],
                },
                elapsed_wall_time_s=round(time.perf_counter() - started, 6),
                completed_at=_now(),
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                updated_at=_now(),
                result={
                    "execution_authority": report["execution_authority"],
                    "failure_scenario_count": report["scenario_count"],
                    "failure_scenario_passed": report["passed_count"],
                    "failure_scenario_status": report["status"],
                    "failure_scenario_report_path": str(report_path),
                    "failure_scenario_results": report["results"],
                    "production_eligibility": False,
                    "scientific_output_created": False,
                    "synthetic_warning": SYNTHETIC_WARNING_FULL,
                },
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
        except asyncio.CancelledError:
            state = self.workspaces.load(workspace_id)
            state.update(
                status="cancelled",
                active_stage="cancelled_by_operator",
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                completed_at=_now(),
                updated_at=_now(),
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            raise
        except Exception as exc:
            state = self.workspaces.load(workspace_id)
            state.update(
                status="failed",
                active_stage="failed",
                elapsed_wall_time_s=round(time.perf_counter() - started, 6),
                completed_at=_now(),
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                updated_at=_now(),
            )
            state.setdefault("failures", []).append(
                {"type": type(exc).__name__, "message": str(exc)}
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)

    async def create_milestone(self, workspace_id: str) -> dict:
        state = self.status(workspace_id)
        if state.get("task_active"):
            raise TestingWorkspaceError("Milestone evidence creation requires an idle workspace")
        try:
            validation = await asyncio.to_thread(
                create_milestone_validation,
                self.workspaces.path(workspace_id),
                state,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise TestingWorkspaceError(str(exc)) from exc
        path = self.workspaces.path(workspace_id) / "milestone_validation.v2.json"
        atomic_write_json(path, validation)
        persisted = self.workspaces.load(workspace_id)
        evidence = validation["canonical_evidence"]
        persisted["milestone_validation"] = {
            "schema_version": validation["schema_version"],
            "status": evidence["status"],
            "validation_digest": validation["validation_digest"],
            "path": str(path),
            "elapsed_wall_time_s": validation["metadata"]["elapsed_wall_time_s"],
        }
        persisted["updated_at"] = _now()
        self.workspaces.save(workspace_id, persisted)
        await self._emit(persisted)
        return validation

    def verify_milestone(self, workspace_id: str) -> dict:
        state = self.status(workspace_id)
        if state.get("task_active"):
            raise TestingWorkspaceError(
                "Read-only milestone verification requires an idle workspace"
            )
        try:
            return verify_milestone_workspace(
                self.workspaces.path(workspace_id),
                state,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise TestingWorkspaceError(str(exc)) from exc

    def _launch_campaign(
        self, workspace_id: str, config: TestingWorkflowConfig
    ) -> None:
        owner_id = f"{self._instance_id}:{workspace_id}"
        self.workspaces.acquire_campaign_lock(workspace_id, owner_id)

        async def locked_campaign() -> None:
            try:
                await self._run_campaign(workspace_id, config)
            finally:
                self.workspaces.release_campaign_lock(workspace_id, owner_id)

        task = asyncio.create_task(
            locked_campaign(),
            name=f"synthetic-campaign-{workspace_id}",
        )
        def release_if_never_started(_task: asyncio.Task) -> None:
            lock = self.workspaces.active_campaign_lock(workspace_id)
            if lock and lock.get("owner_id") == owner_id:
                self.workspaces.release_campaign_lock(workspace_id, owner_id)

        task.add_done_callback(release_if_never_started)
        self._tasks[workspace_id] = task

    async def pause_after_current_run(self, workspace_id: str) -> dict:
        state = self.status(workspace_id)
        if state.get("workflow_profile") != "synthetic_full_campaign.v1":
            raise TestingWorkspaceError("Pause applies only to a full synthetic campaign")
        if state.get("status") not in {"queued", "running"}:
            raise TestingWorkspaceError("Campaign is not running")
        if int((state.get("run_progress") or {}).get("completed") or 0) >= CAMPAIGN_RUN_COUNT:
            raise TestingWorkspaceError("Campaign publications are already finalizing")
        state.pop("task_active", None)
        state["pause_requested"] = True
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        return self.status(workspace_id)

    async def cancel_before_next_run(self, workspace_id: str) -> dict:
        state = self.status(workspace_id)
        if state.get("workflow_profile") != "synthetic_full_campaign.v1":
            raise TestingWorkspaceError("Cancel applies only to a full synthetic campaign")
        if state.get("status") not in {"queued", "running", "paused", "interrupted"}:
            raise TestingWorkspaceError("Campaign cannot be cancelled in its current state")
        if int((state.get("run_progress") or {}).get("completed") or 0) >= CAMPAIGN_RUN_COUNT:
            raise TestingWorkspaceError("Campaign publications are already finalizing")
        state.pop("task_active", None)
        state["cancel_requested"] = True
        if state.get("status") in {"paused", "interrupted"}:
            state["status"] = "cancelled"
            state["active_stage"] = "cancelled_before_next_run"
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        return self.status(workspace_id)

    async def cancel_now(self, workspace_id: str) -> dict:
        """Cancel any synthetic workflow now and wait for task teardown."""

        state = self.status(workspace_id)
        if state.get("status") not in {
            "queued", "running", "stopping", "paused", "interrupted"
        }:
            raise TestingWorkspaceError("Synthetic test is not active")
        task = self._tasks.get(workspace_id)
        state.pop("task_active", None)
        if task is None or task.done():
            state.update(
                status="cancelled",
                active_stage="cancelled_by_operator",
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                completed_at=_now(),
                updated_at=_now(),
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            return self.status(workspace_id)

        state.update(
            status="stopping",
            active_stage="cancelling_now",
            estimated_remaining_wall_time_s=None,
            estimated_completion_at=None,
            updated_at=_now(),
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        final = self.workspaces.load(workspace_id)
        if final.get("status") != "cancelled":
            final.update(
                status="cancelled",
                active_stage="cancelled_by_operator",
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                completed_at=_now(),
                updated_at=_now(),
            )
            self.workspaces.save(workspace_id, final)
            await self._emit(final)
        return self.status(workspace_id)

    async def resume_full_campaign(self, workspace_id: str) -> dict:
        state = self.status(workspace_id)
        self.assert_no_active_workflow()
        if state.get("workflow_profile") != "synthetic_full_campaign.v1":
            raise TestingWorkspaceError("Resume applies only to a full synthetic campaign")
        if state.get("status") not in {"paused", "interrupted", "failed"}:
            raise TestingWorkspaceError(
                "Campaign is not paused, interrupted, or recoverably failed"
            )
        completed_runs = int(
            (state.get("run_progress") or {}).get("completed") or 0
        )
        if (
            state.get("status") == "failed"
            and not state.get("retry_available", True)
            and completed_runs != CAMPAIGN_RUN_COUNT
        ):
            raise TestingWorkspaceError("Campaign failure is not recoverable")
        if state.get("task_active"):
            raise TestingWorkspaceError("Campaign task is already active")
        config_data = state["configuration"]
        config = TestingWorkflowConfig(
            profile_id="synthetic_full_campaign.v1",
            clock_mode=ClockMode(config_data["clock_mode"]),
            run_slot=1,
            seed=int(config_data["seed"]),
            workspace_id=workspace_id,
            validation_scope=config_data.get("validation_scope"),
        )
        state.pop("task_active", None)
        state.update(
            status="queued",
            active_stage=(
                "restart_recovery"
                if state.get("status") == "interrupted"
                else "failure_retry_queued"
                if state.get("status") == "failed"
                else "resume_queued"
            ),
            pause_requested=False,
            cancel_requested=False,
            retry_available=False,
            updated_at=_now(),
        )
        self.workspaces.save(workspace_id, state)
        self._launch_campaign(workspace_id, config)
        await self._emit(state)
        return self.status(workspace_id)

    async def _run_campaign(
        self, workspace_id: str, config: TestingWorkflowConfig
    ) -> None:
        state = self.workspaces.load(workspace_id)
        campaign_started = time.perf_counter()
        elapsed_before_session = float(state.get("elapsed_wall_time_s") or 0.0)
        if not state.get("started_at"):
            state["started_at"] = _now()
        if state.get("cancel_requested"):
            state.update(status="cancelled", active_stage="cancelled_before_next_run")
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            return
        if state.get("pause_requested"):
            state.update(status="paused", active_stage="paused_between_runs")
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            return
        state.update(status="running", active_stage="acquisition", updated_at=_now())
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        try:
            completed = list(state.get("completed_run_results") or [])
            for slot in range(len(completed) + 1, CAMPAIGN_RUN_COUNT + 1):
                self._check_tier4_storage(
                    workspace_id, "before_run", remaining_runs=CAMPAIGN_RUN_COUNT + 1 - slot
                )
                run_started = time.perf_counter()
                run_config = TestingWorkflowConfig(
                    profile_id="synthetic_full_campaign.v1",
                    clock_mode=config.clock_mode,
                    run_slot=slot,
                    seed=config.seed + slot - 1,
                    workspace_id=workspace_id,
                )

                def progress(event: dict, *, current_slot: int = slot) -> None:
                    self._record_campaign_progress(
                        workspace_id,
                        campaign_started,
                        current_slot,
                        event,
                        elapsed_before_session,
                    )

                result = await execute_synthetic_single_run(
                    self.workspaces.path(workspace_id),
                    run_config,
                    progress=progress,
                    config_fingerprint=(state.get("arm_manifest") or {}).get(
                        "config_fingerprint"
                    ),
                    capacity_check=(
                        lambda stage: self._check_tier4_storage(
                            workspace_id, stage, remaining_runs=CAMPAIGN_RUN_COUNT + 1 - slot
                        )
                        if config.validation_scope
                        else None
                    ),
                )
                state = self.workspaces.load(workspace_id)
                completed = list(state.get("completed_run_results") or [])
                completed.append(result)
                state["completed_run_results"] = completed
                state["run_progress"] = {"completed": len(completed), "total": CAMPAIGN_RUN_COUNT}
                state["epoch_progress"] = {
                    "completed": len(completed) * CAMPAIGN_EPOCHS_PER_RUN,
                    "total": CAMPAIGN_TOTAL_EPOCHS,
                }
                state["nominal_experiment_time_s"] = round(
                    sum(float(row["nominal_duration_s"]) for row in completed), 3
                )
                state.setdefault("stage_timings_s", {})[f"run_{slot:02d}"] = round(
                    time.perf_counter() - run_started, 3
                )
                elapsed = elapsed_before_session + time.perf_counter() - campaign_started
                state["elapsed_wall_time_s"] = round(elapsed, 3)
                mean_run = elapsed / len(completed)
                state["estimated_remaining_wall_time_s"] = round(
                    mean_run * (CAMPAIGN_RUN_COUNT - len(completed)), 3
                )
                state["estimated_completion_at"] = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=state["estimated_remaining_wall_time_s"])
                ).isoformat()
                state["updated_at"] = _now()
                if state.get("cancel_requested"):
                    state.update(
                        status="cancelled",
                        active_stage="cancelled_before_next_run",
                    )
                    self.workspaces.save(workspace_id, state)
                    await self._emit(state)
                    return
                if state.get("pause_requested"):
                    state.update(status="paused", active_stage="paused_between_runs")
                    self.workspaces.save(workspace_id, state)
                    await self._emit(state)
                    return
                self.workspaces.save(workspace_id, state)
                await self._emit(state)

            await self._finalize_campaign(
                workspace_id, campaign_started, elapsed_before_session
            )
        except asyncio.CancelledError:
            state = self.workspaces.load(workspace_id)
            state.update(
                status="cancelled",
                active_stage="cancelled_by_operator",
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                completed_at=_now(),
                updated_at=_now(),
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            raise
        except Exception as exc:
            state = self.workspaces.load(workspace_id)
            failed_stage = state.get("active_stage")
            storage_failure = exc if isinstance(exc, StorageCapacityError) else None
            if storage_failure is None and isinstance(exc, OSError) and (
                exc.errno == 28 or getattr(exc, "winerror", None) == 112
            ):
                storage_failure = StorageCapacityError({
                    "schema_version": "tier4_storage_capacity_check.v1",
                    "stage": str(failed_stage or "filesystem_write"),
                    "estimated_peak_additional_bytes": 0,
                    "required_safety_reserve_bytes": 0,
                    "total_required_free_bytes": 0,
                    "available_bytes": 0,
                    "difference_bytes": 1,
                    "status": "blocked_enospc",
                })
            state.update(
                status="blocked" if storage_failure else "failed",
                active_stage="storage_blocked" if storage_failure else "failed",
                failed_stage=failed_stage,
                retry_available=True,
                elapsed_wall_time_s=round(
                    elapsed_before_session + time.perf_counter() - campaign_started,
                    3,
                ),
                updated_at=_now(),
                production_eligibility=False,
                formal_slot_effect="none",
            )
            if storage_failure:
                state["storage_capacity_block"] = storage_failure.check
                state["storage_capacity_last_check"] = storage_failure.check
            state.setdefault("failures", []).append(
                {
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "failed_run": state.get("current_run"),
                    "completed_runs_preserved": len(
                        state.get("completed_run_results") or []
                    ),
                    "recorded_at": _now(),
                }
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)

    def _check_tier4_storage(
        self, workspace_id: str, stage: str, *, remaining_runs: int = 0
    ) -> dict | None:
        state = self.workspaces.load(workspace_id)
        estimate = state.get("storage_budget")
        if not estimate:
            return None
        additional, reserve = stage_budget(
            estimate, stage, remaining_runs=remaining_runs
        )
        try:
            check = capacity_check(
                self.workspaces.path(workspace_id),
                stage=stage,
                estimated_additional_bytes=additional,
                required_safety_reserve_bytes=reserve,
                disk_usage_provider=self._storage_disk_usage_provider,
            )
        except StorageCapacityError as exc:
            state["storage_capacity_last_check"] = exc.check
            state["storage_capacity_block"] = exc.check
            state["updated_at"] = _now()
            self.workspaces.save(workspace_id, state)
            raise
        state["storage_capacity_last_check"] = check
        state["storage_capacity_block"] = None
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        return check

    def _record_campaign_progress(
        self,
        workspace_id: str,
        started_perf: float,
        run_slot: int,
        event: dict,
        elapsed_before_session: float = 0.0,
    ) -> None:
        raw_stage = str(event.get("stage") or "running")
        stage = "simulating_run" if raw_stage in {"protocol", "acquisition"} else raw_stage
        observed_at = time.perf_counter()
        if (
            stage == "simulating_run"
            and observed_at - self._last_progress_at.get(workspace_id, 0.0) < 1.0
        ):
            return
        nominal = float(event.get("nominal_elapsed_s") or 0.0)
        protocol = event.get("protocol") or {}
        conductor = protocol.get("conductor") or protocol
        current_block = conductor.get("current_block") or {}
        state = self.workspaces.load(workspace_id)
        completed_runs = len(state.get("completed_run_results") or [])
        prior_epoch_total = int(
            (state.get("epoch_progress") or {}).get("completed") or 0
        )
        prior_within_run = max(0, prior_epoch_total - completed_runs * 96)
        observed_block = (
            current_block.get("index")
            if current_block.get("index") is not None
            else conductor.get("completed_blocks")
        )
        within_run = max(
            0,
            min(
                96,
                max(
                    prior_within_run,
                    int(observed_block) if observed_block is not None else 0,
                ),
            ),
        )
        key = (run_slot, stage, int(nominal // 5), within_run)
        if self._last_progress_key.get(workspace_id) == key:
            return
        self._last_progress_key[workspace_id] = key
        self._last_progress_at[workspace_id] = observed_at
        state["elapsed_wall_time_s"] = round(
            elapsed_before_session + time.perf_counter() - started_perf, 3
        )
        completed_nominal = sum(
            float(row.get("nominal_duration_s") or 0.0)
            for row in state.get("completed_run_results") or []
        )
        state["active_stage"] = stage
        state["current_run"] = run_slot
        if current_block.get("rate_hz") is not None:
            state["current_condition_hz"] = int(current_block["rate_hz"])
        state["run_progress"] = {"completed": completed_runs, "total": CAMPAIGN_RUN_COUNT}
        state["epoch_progress"] = {
            "completed": completed_runs * CAMPAIGN_EPOCHS_PER_RUN + within_run,
            "total": CAMPAIGN_TOTAL_EPOCHS,
        }
        state["nominal_experiment_time_s"] = round(
            completed_nominal + nominal, 3
        )
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._schedule_emit(loop, state)

    async def _finalize_campaign(
        self,
        workspace_id: str,
        started_perf: float,
        elapsed_before_session: float = 0.0,
    ) -> None:
        state = self.workspaces.load(workspace_id)
        data_root = self.workspaces.path(workspace_id) / "data"
        run_results = list(state["completed_run_results"])
        if len(run_results) != CAMPAIGN_RUN_COUNT:
            raise TestingWorkspaceError(
                f"Campaign finalization requires exactly {CAMPAIGN_RUN_COUNT} ordinary Run results"
            )
        stages = IndependentPipelineStages(data_root)
        stage_started = time.perf_counter()
        self._check_tier4_storage(workspace_id, "before_experiment_extraction")
        state.update(active_stage="ordinary_testing_dataset", analysis_progress="pending")
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        dataset_stage = await asyncio.to_thread(
            stages.execute,
            "build_experiment_extraction",
            {
                # read from this campaign's own persisted state -- the
                # consequence of the Arm manifest's purpose stamped there
                # at start_full_campaign -- never a second, independent
                # "PIPELINE_TEST" literal.
                "purpose": state["purpose"],
                "campaign_context": workspace_id,
                "run_results": run_results,
                "dataset_config_id": "experiment1_pipeline_test_complete24_v1",
            },
        )
        if dataset_stage.status.value != "completed" or not dataset_stage.output_ref:
            raise TestingWorkspaceError(
                f"Ordinary PIPELINE_TEST dataset failed: {dataset_stage.to_dict()}"
            )
        dataset = dataset_stage.output_ref
        state["stage_timings_s"]["ordinary_testing_dataset"] = round(
            time.perf_counter() - stage_started, 3
        )
        stage_started = time.perf_counter()
        self._check_tier4_storage(workspace_id, "before_analysis")
        state.update(active_stage="scientific_analysis", analysis_progress="running")
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        analysis_stage = await asyncio.to_thread(
            stages.execute,
            "run_scientific_analysis",
            {"dataset_id": dataset["dataset_id"]},
        )
        if analysis_stage.status.value != "completed" or not analysis_stage.output_ref:
            raise TestingWorkspaceError(
                f"Ordinary PIPELINE_TEST analysis failed: {analysis_stage.to_dict()}"
            )
        analysis = analysis_stage.output_ref
        analysis_payload = verify_ordinary_analysis(
            analysis["path"], expected_analysis_id=analysis["analysis_id"]
        )["manifest"]
        state["stage_timings_s"]["scientific_analysis"] = round(
            time.perf_counter() - stage_started, 3
        )
        stage_started = time.perf_counter()
        self._check_tier4_storage(workspace_id, "before_report")
        state.update(
            active_stage="render_only_report",
            analysis_progress="complete",
            report_progress="running",
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)
        report_stage = await asyncio.to_thread(
            stages.execute,
            "generate_report",
            {"analysis_id": analysis["analysis_id"]},
        )
        if report_stage.status.value != "completed" or not report_stage.output_ref:
            raise TestingWorkspaceError(
                f"Ordinary PIPELINE_TEST report failed: {report_stage.to_dict()}"
            )
        report = report_stage.output_ref
        report_payload = get_ordinary_report(data_root, report["report_id"])
        state["stage_timings_s"]["render_only_report"] = round(
            time.perf_counter() - stage_started, 3
        )
        self.workspaces.save(workspace_id, state)
        expectation = validate_synthetic_campaign(
            data_root=data_root,
            run_results=run_results,
            experiment=dataset,
            analysis=analysis,
            report=report,
        )
        expectation_path = self.workspaces.path(workspace_id) / "synthetic_expectation_report.v1.json"
        atomic_write_json(expectation_path, expectation)
        if expectation["status"] != "pass":
            raise TestingWorkspaceError(
                "Synthetic expectation validation failed: "
                + ", ".join(expectation["failed_checks"])
            )

        wall = elapsed_before_session + time.perf_counter() - started_perf
        nominal = sum(float(row["nominal_duration_s"]) for row in run_results)
        state = self.workspaces.load(workspace_id)
        state.update(
            status="complete",
            active_stage="complete",
            run_progress={"completed": CAMPAIGN_RUN_COUNT, "total": CAMPAIGN_RUN_COUNT},
            epoch_progress={"completed": CAMPAIGN_TOTAL_EPOCHS, "total": CAMPAIGN_TOTAL_EPOCHS},
            analysis_progress="complete",
            report_progress="complete",
            nominal_experiment_time_s=round(nominal, 3),
            elapsed_wall_time_s=round(wall, 3),
            estimated_remaining_wall_time_s=0.0,
            estimated_completion_at=_now(),
            speed_up_factor=round(nominal / wall, 3) if wall > 0 else None,
            completed_at=_now(),
            updated_at=_now(),
            result={
                "run_count": CAMPAIGN_RUN_COUNT,
                "epoch_count": CAMPAIGN_TOTAL_EPOCHS,
                "nominal_epoch_duration_s": 10.0,
                "nominal_samples_per_epoch": {"wireless": 1250, "sd": 2500},
                "experiment_dataset": dataset,
                "run_features": [row["run_features"] for row in run_results],
                "analysis": analysis,
                "analysis_result_states": analysis_payload["result_states"],
                "report": report,
                "report_markings": report_payload["markings"],
                "expectation_report_path": str(expectation_path),
                "expectation_status": expectation["status"],
                "synthetic_warning": SYNTHETIC_WARNING_FULL,
            },
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)

    async def _run_single(
        self, workspace_id: str, config: TestingWorkflowConfig
    ) -> None:
        state = self.workspaces.load(workspace_id)
        started_perf = time.perf_counter()
        state.update(
            status="running",
            active_stage="acquisition",
            started_at=_now(),
            updated_at=_now(),
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)

        def progress(event: dict) -> None:
            self._record_progress(workspace_id, started_perf, event)

        try:
            result = await execute_synthetic_single_run(
                self.workspaces.path(workspace_id),
                config,
                progress=progress,
                config_fingerprint=(state.get("arm_manifest") or {}).get(
                    "config_fingerprint"
                ),
            )
        except asyncio.CancelledError:
            state = self.workspaces.load(workspace_id)
            state.update(
                status="cancelled",
                active_stage="cancelled_by_operator",
                estimated_remaining_wall_time_s=0.0,
                estimated_completion_at=_now(),
                completed_at=_now(),
                updated_at=_now(),
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            raise
        except Exception as exc:
            state = self.workspaces.load(workspace_id)
            state.update(
                status="failed",
                active_stage="failed",
                elapsed_wall_time_s=round(time.perf_counter() - started_perf, 3),
                updated_at=_now(),
            )
            state.setdefault("failures", []).append(
                {"type": type(exc).__name__, "message": str(exc)}
            )
            self.workspaces.save(workspace_id, state)
            await self._emit(state)
            return
        wall = time.perf_counter() - started_perf
        nominal = float(result.get("nominal_duration_s") or 0.0)
        result = {**result, "operator_result": _single_run_operator_result(result)}
        state = self.workspaces.load(workspace_id)
        state.update(
            status="complete",
            active_stage="complete",
            run_progress={"completed": 1, "total": 1},
            epoch_progress={"completed": 96, "total": 96},
            analysis_progress="complete",
            report_progress="complete",
            nominal_experiment_time_s=round(nominal, 3),
            elapsed_wall_time_s=round(wall, 3),
            speed_up_factor=(round(nominal / wall, 3) if wall > 0 else None),
            completed_at=_now(),
            updated_at=_now(),
            result=result,
            estimated_remaining_wall_time_s=0.0,
            estimated_completion_at=_now(),
        )
        self.workspaces.save(workspace_id, state)
        await self._emit(state)

    def _record_progress(
        self, workspace_id: str, started_perf: float, event: dict
    ) -> None:
        raw_stage = str(event.get("stage") or "running")
        stage = "simulating_run" if raw_stage in {"protocol", "acquisition"} else raw_stage
        observed_at = time.perf_counter()
        if (
            stage == "simulating_run"
            and observed_at - self._last_progress_at.get(workspace_id, 0.0) < 1.0
        ):
            return
        nominal = float(event.get("nominal_elapsed_s") or 0.0)
        protocol = event.get("protocol") or {}
        conductor = protocol.get("conductor") or protocol
        current_block = conductor.get("current_block") or {}
        completed_epochs = max(
            0,
            min(
                96,
                int(
                    current_block.get("index")
                    if current_block.get("index") is not None
                    else conductor.get("completed_blocks") or 0
                ),
            ),
        )
        key = (stage, int(nominal // 5), completed_epochs)
        if self._last_progress_key.get(workspace_id) == key:
            return
        self._last_progress_key[workspace_id] = key
        self._last_progress_at[workspace_id] = observed_at
        state = self.workspaces.load(workspace_id)
        state["active_stage"] = stage
        state["elapsed_wall_time_s"] = round(
            time.perf_counter() - started_perf, 3
        )
        if nominal:
            state["nominal_experiment_time_s"] = round(nominal, 3)
        if completed_epochs:
            state["epoch_progress"] = {
                "completed": completed_epochs,
                "total": 96,
            }
        if stage == "analysis":
            state["analysis_progress"] = "running"
        if stage == "report":
            state["analysis_progress"] = "complete"
            state["report_progress"] = "running"
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._schedule_emit(loop, state)

    def _schedule_emit(self, loop: asyncio.AbstractEventLoop, state: dict) -> None:
        task = loop.create_task(self._emit(state), name="diagnostics-campaign-event")
        self._event_tasks.add(task)

        def completed(finished: asyncio.Task) -> None:
            self._event_tasks.discard(finished)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                logger.warning("Diagnostics campaign event delivery failed: %s", error)

        task.add_done_callback(completed)

    async def _emit(self, state: dict) -> None:
        if self._broadcaster is not None:
            await self._broadcaster(
                {"type": "diagnostics_campaign_state.v1", "campaign": state}
            )

    def report_artifact(self, workspace_id: str) -> tuple[dict, Path]:
        state = self.status(workspace_id)
        result = state.get("result") or {}
        report_ref = result.get("report") or {}
        report_id = report_ref.get("report_id")
        if not report_id:
            raise TestingWorkspaceError("Synthetic report is not available")
        report = get_ordinary_report(
            self.workspaces.path(workspace_id) / "data", report_id
        )
        path = Path(report["path"]) / "report.html"
        if not path.is_file():
            raise TestingWorkspaceError("Synthetic report artifact is missing")
        return report, path

    def generate_scientific_review_report(self, workspace_id: str) -> dict:
        """Generate/reuse the full scientific-format report for a completed synthetic campaign."""

        state = self.status(workspace_id)
        if state.get("workflow_profile") != "synthetic_full_campaign.v1":
            raise TestingWorkspaceError(
                "Scientific-format review reports belong only to the complete 24-Run synthetic experiment"
            )
        if state.get("status") != "complete":
            raise TestingWorkspaceError(
                "Complete all 24 synthetic Runs before generating the scientific-format report"
            )
        result = dict(state.get("result") or {})
        analysis = result.get("analysis") or {}
        analysis_id = analysis.get("analysis_id")
        if not analysis_id:
            raise TestingWorkspaceError(
                "The completed campaign has no verified analysis authority"
            )
        data_root = self.workspaces.path(workspace_id) / "data"
        generated = generate_ordinary_report(
            analysis_id,
            OrdinaryReportConfig(data_root),
        )
        payload = get_ordinary_report(data_root, generated.report_id)
        review_ref = {
            **asdict(generated),
            "generated_at": _now(),
            "markings": payload.get("markings") or [],
            "synthetic_data": True,
            "presentation_role": "real_experiment_format_review_only",
        }
        result["synthetic_scientific_review_report"] = review_ref
        state["result"] = result
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        return {
            "status": "ready",
            "workspace_id": workspace_id,
            "report_id": generated.report_id,
            "outcome": generated.outcome,
            "synthetic_data": True,
            "report_url": (
                f"/api/diagnostics/testing/workspaces/{workspace_id}/"
                "scientific-report/sealed"
            ),
        }

    def scientific_review_report_artifact(
        self, workspace_id: str,
    ) -> tuple[dict, Path]:
        state = self.status(workspace_id)
        result = state.get("result") or {}
        report_ref = result.get("synthetic_scientific_review_report") or {}
        report_id = report_ref.get("report_id")
        if not report_id:
            raise TestingWorkspaceError(
                "Generate the synthetic scientific-format report first"
            )
        report = get_ordinary_report(
            self.workspaces.path(workspace_id) / "data", report_id
        )
        path = Path(report["path"]) / "report.html"
        if not path.is_file():
            raise TestingWorkspaceError("Synthetic scientific-format report is missing")
        return report, path

    def delete(self, workspace_id: str, *, confirmed: bool = False) -> None:
        if not confirmed:
            raise TestingWorkspaceError("Explicit cleanup confirmation is required")
        if workspace_id in self._tasks and not self._tasks[workspace_id].done():
            raise TestingWorkspaceError("An active testing workspace cannot be deleted")
        if self.workspaces.active_campaign_lock(workspace_id) is not None:
            raise TestingWorkspaceError("An active testing workspace cannot be deleted")
        state = self.status(workspace_id)
        if state.get("preserved", True):
            raise TestingWorkspaceError(
                "Clear Preserve workspace before deletion"
            )
        self.workspaces.delete(workspace_id)

    def execute_cleanup_entry(
        self,
        *,
        plan_path: str | Path,
        seal_path: str | Path,
        workspace_id: str,
        confirmed: bool = False,
    ) -> dict:
        """Execute one exact entry from a sealed maintenance dry-run plan."""

        if not confirmed:
            raise TestingWorkspaceError("Explicit cleanup confirmation is required")
        plan = verify_cleanup_plan(plan_path, seal_path)
        if (
            Path(plan.get("workspace_root", "")).resolve(strict=False)
            != self.workspaces.root
            or Path(plan.get("production_data_root", "")).resolve(strict=False)
            != self.workspaces.production_data_root
        ):
            raise TestingWorkspaceError("Cleanup plan belongs to a different data root")
        if workspace_id not in plan.get("target_ids", []):
            raise TestingWorkspaceError("Workspace is not an exact cleanup-plan target")
        if workspace_id in plan.get("retained_ids", []):
            raise TestingWorkspaceError("Retained workspace cannot be deleted")
        entries = [
            row for row in plan.get("entries", [])
            if row.get("workspace_id") == workspace_id
        ]
        if len(entries) != 1 or entries[0].get("approved") is not True:
            raise TestingWorkspaceError("Cleanup-plan entry is missing or not approved")
        if workspace_id in self._tasks and not self._tasks[workspace_id].done():
            raise TestingWorkspaceError("An active testing workspace cannot be deleted")
        if self.workspaces.active_campaign_lock(workspace_id) is not None:
            raise TestingWorkspaceError("An active testing workspace cannot be deleted")
        observed = self.workspaces.inspect_cleanup_candidate(
            workspace_id, allow_legacy_authority=True
        )
        expected = entries[0]
        stable_keys = (
            "workspace_id",
            "workspace_path",
            "purpose",
            "workflow_profile",
            "status",
            "authority_status",
            "file_count",
            "directory_count",
            "byte_count",
            "main_experiment_evidence_count",
            "technical_validation_evidence_count",
            "links_or_reparse_points_count",
        )
        if any(observed.get(key) != expected.get(key) for key in stable_keys):
            raise TestingWorkspaceError(
                "Workspace changed after the cleanup dry run; execution refused"
            )
        closeout = expected.get("closeout")
        if closeout:
            manifest_path = Path(closeout.get("manifest_path", ""))
            if not manifest_path.is_file():
                raise TestingWorkspaceError("Required workspace closeout is missing")
            digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            if closeout.get("manifest_sha256") != f"sha256:{digest}":
                raise TestingWorkspaceError("Required workspace closeout changed")

        transaction_id = canonical_json_sha256(
            {
                "schema_version": "synthetic_workspace_cleanup_transaction_identity.v1",
                "plan_id": plan["plan_id"],
                "workspace_id": workspace_id,
            }
        )
        transaction_path = (
            self._cleanup_transaction_root
            / transaction_id.split(":", 1)[-1]
            / "cleanup_transaction.v1.json"
        )
        transaction = {
            "schema_version": "synthetic_workspace_cleanup_transaction.v1",
            "transaction_id": transaction_id,
            "plan_id": plan["plan_id"],
            "workspace_id": workspace_id,
            "workspace_path": observed["workspace_path"],
            "reclaimed_bytes": observed["byte_count"],
            "status": "intent_recorded",
            "created_at": _now(),
            "completed_at": None,
        }
        atomic_write_json(transaction_path, transaction, canonical=True)
        try:
            self.set_preserved(workspace_id, False)
            self.workspaces.delete(workspace_id, allow_legacy_authority=True)
        except Exception as exc:
            transaction.update(
                status="failed",
                failure={"type": type(exc).__name__, "message": str(exc)},
                completed_at=_now(),
            )
            atomic_write_json(transaction_path, transaction, canonical=True)
            raise
        retained_verifications = []
        try:
            for retained_id in plan.get("retained_ids", []):
                retained = self.workspaces.inspect_cleanup_candidate(
                    retained_id, allow_legacy_authority=True
                )
                retained_verifications.append(
                    {
                        "workspace_id": retained_id,
                        "workspace_path": retained["workspace_path"],
                        "root_present": True,
                        "file_count": retained["file_count"],
                        "byte_count": retained["byte_count"],
                        "links_or_reparse_points_count": retained[
                            "links_or_reparse_points_count"
                        ],
                        "main_experiment_evidence_count": retained[
                            "main_experiment_evidence_count"
                        ],
                        "technical_validation_evidence_count": retained[
                            "technical_validation_evidence_count"
                        ],
                    }
                )
        except Exception as exc:
            transaction.update(
                status="retained_verification_failed_after_deletion",
                failure={"type": type(exc).__name__, "message": str(exc)},
                exact_root_absent=True,
                completed_at=_now(),
            )
            atomic_write_json(transaction_path, transaction, canonical=True)
            raise
        transaction.update(
            status="complete",
            completed_at=_now(),
            exact_root_absent=True,
            retained_workspace_verifications=retained_verifications,
        )
        atomic_write_json(transaction_path, transaction, canonical=True)
        return transaction

    def set_preserved(self, workspace_id: str, preserved: bool) -> dict:
        state = self.status(workspace_id)
        if state.get("task_active"):
            raise TestingWorkspaceError(
                "Workspace preservation cannot change during an active atomic workflow"
            )
        state.pop("task_active", None)
        state["preserved"] = bool(preserved)
        state["updated_at"] = _now()
        self.workspaces.save(workspace_id, state)
        return self.status(workspace_id)
