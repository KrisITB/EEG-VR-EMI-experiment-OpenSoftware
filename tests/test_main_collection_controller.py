from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.acquisition.main_collection import MainCollectionController
from eeg.contracts.purpose import AcquisitionPurpose


def test_controller_loads_pre_projection_state_with_safe_defaults(tmp_path):
    executor = SyntheticMainExecutor()
    controller = MainCollectionController(tmp_path, executor)
    legacy_state = controller._initial()
    legacy_state["current_formal_slot"] = 7
    for key in (
        "acquisition_cursor_slot",
        "acceptance_cursor_slot",
        "provisional_acquired_count",
        "acquired_pending_sd_count",
        "pending_qc_count",
        "pair_recollection_count",
    ):
        legacy_state.pop(key)
    controller.state_path.parent.mkdir(parents=True, exist_ok=True)
    controller.state_path.write_text(json.dumps(legacy_state), encoding="utf-8")

    reloaded = MainCollectionController(tmp_path, executor).status()

    assert reloaded["acquisition_cursor_slot"] == 7
    assert reloaded["acceptance_cursor_slot"] == 7
    assert reloaded["provisional_acquired_count"] == 0
    assert reloaded["acquired_pending_sd_count"] == 0
    assert reloaded["pending_qc_count"] == 0
    assert reloaded["pair_recollection_count"] == 0


class SyntheticMainExecutor:
    """Hardware-boundary adapter; the production controller remains under test."""

    def __init__(self, *, failure: tuple | None = None, block_slot: int | None = None, block_phase: str = "acquiring", storage_fail_after: int | None = None, authority_failure_after: tuple[int, str] | None = None):
        self.allocation = FrozenAllocationRuntime()
        self.failure = failure
        self.block_slot = block_slot
        self.block_phase = block_phase
        self.storage_fail_after = storage_fail_after
        self.authority_failure_after = authority_failure_after
        self.accepted: list[int] = []
        self.attempts: dict[int, list[dict]] = {}
        self.active: dict | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.abort_calls = 0
        self.completion_reconciliations = 0
        self.status_polls = 0
        self.invalidate_boundary_calls: list[str] = []
        self.live_rail = {
            "status": "clear",
            "channels": [],
            "rail_channel_mask": 0,
            "threshold_uv": 187000.0,
            "observed_at": "2026-08-17T12:00:00+00:00",
            "source_sample_identity": "synthetic-current-sample",
        }

    def invalidate_boundary(self, reason: str) -> None:
        # B3 (round-33 independent review): MainCollectionController now
        # calls this on every pause/reconnect/retry -- a real, recording
        # conformer (not an AttributeError swallowed by the controller's own
        # fail-safe try/except) keeps this fixture's behaviour visible.
        self.invalidate_boundary_calls.append(reason)

    async def authority_status(self):
        self.status_polls += 1
        slot = next((n for n in range(1, 25) if n not in self.accepted), None)
        if slot is None and self.completion_reconciliations == 0:
            self.completion_reconciliations += 1
        blocked = (
            self.authority_failure_after is not None
            and len(self.accepted) >= self.authority_failure_after[0]
            and len(self.accepted) < 24
        )
        return {
            "status": "blocked" if blocked else "ready" if slot is not None or len(self.accepted) == 24 else "blocked",
            "start_allowed": slot is not None and not blocked,
            "blocking_reasons": [self.authority_failure_after[1]] if blocked else [],
            "current_slot": slot,
            "accepted_runs": len(self.accepted),
            "storage_ready": self.storage_fail_after is None or len(self.accepted) < self.storage_fail_after,
            "live_rail_safety": dict(self.live_rail),
        }

    async def execute_slot(self, slot, stop_requested, phase_changed):
        attempt_number = len(self.attempts.setdefault(slot, [])) + 1
        allocation = self.allocation.execution_snapshot(slot, AcquisitionPurpose.MAIN_EXPERIMENT)
        attempt = {
            "run_id": f"run_{slot:03d}",
            "attempt_id": f"attempt_{attempt_number:02d}",
            "status": "RECORDING",
            "allocation": allocation,
            "first_epoch": 1,
        }
        self.attempts[slot].append(attempt)
        self.active = attempt
        phases = (
            ("preflight_impedance", {"preflight_status": "passed"}),
            ("acquiring", {"epoch_progress": {"completed": 1, "total": 96}}),
            ("postflight_impedance", {"postflight_status": "passed", "epoch_progress": {"completed": 96, "total": 96}}),
            ("awaiting_sd", {"sd_status": "attached"}),
            ("running_operational_qc", None),
            ("accepting", None),
        )
        for phase, details in phases:
            await phase_changed(phase, {"current_run_id": attempt["run_id"], "current_attempt_id": attempt["attempt_id"], **(details or {})})
            if self.failure and self.failure[:2] == (slot, phase):
                code = self.failure[2] if len(self.failure) > 2 else f"{phase}_failed"
                if code == "unexpected_internal_exception":
                    raise RuntimeError("injected controller-boundary failure")
                attempt["status"] = "QC_FAILED" if phase == "running_operational_qc" else "ABORTED"
                self.active = None
                return {**attempt, "status": "gate_failed", "reason_code": code, "reason": f"Injected {code} failure"}
            if self.block_slot == slot and phase == self.block_phase:
                self.started.set()
                while not self.release.is_set() and not stop_requested.is_set():
                    await asyncio.sleep(0)
            if stop_requested.is_set():
                attempt["status"] = "ABORTED"
                self.active = None
                return {**attempt, "status": "aborted"}
            await asyncio.sleep(0)
        attempt["status"] = "ACCEPTED"
        self.accepted.append(slot)
        self.active = None
        return {**attempt, "status": "accepted", "accepted_count": len(self.accepted)}

    async def abort_current(self, reason):
        self.abort_calls += 1
        if self.active is not None:
            self.active["status"] = "ABORTED"
        return {"status": "aborted", "reason": reason}

    async def reconcile_restart(self, state, invocation_reason):
        if self.active is not None:
            self.active["status"] = "ABORTED"
            self.active = None
        return {"ready": True, "reconciliation_reason": invocation_reason}


class SyntheticProvisionalExecutor:
    """Model safe physical completion with all acceptance left untouched."""

    def __init__(self):
        self.acquired: list[int] = []
        self.accepted: list[int] = []
        self.attempts: dict[int, list[dict]] = {}

    async def authority_status(self):
        slot = next((number for number in range(1, 25) if number not in self.acquired), None)
        return {
            "status": "ready" if slot is not None else "blocked",
            "start_allowed": slot is not None,
            "blocking_reasons": [],
            "current_slot": slot,
            "acquisition_cursor_slot": slot,
            "acceptance_cursor_slot": 1,
            "accepted_runs": 0,
            "provisional_acquired_count": len(self.acquired),
            "pending_sd_count": len(self.acquired),
            "pending_qc_count": 0,
            "storage_ready": True,
            "live_rail_safety": {"status": "clear"},
        }

    async def execute_slot(self, slot, stop_requested, phase_changed):
        attempt = {
            "run_id": f"run_{slot:03d}",
            "attempt_id": "attempt_01",
            "status": "AWAITING_SD",
        }
        self.attempts.setdefault(slot, []).append(attempt)
        await phase_changed(
            "awaiting_sd",
            {
                "current_run_id": attempt["run_id"],
                "current_attempt_id": attempt["attempt_id"],
                "epoch_progress": {"completed": 96, "total": 96},
                "postflight_status": "passed",
                "sd_status": "safely_closed_deferred_ingest",
            },
        )
        self.acquired.append(slot)
        return {
            **attempt,
            "status": "provisionally_acquired",
            "provisional_acquired_count": len(self.acquired),
            "acquired_pending_sd_count": len(self.acquired),
        }

    async def abort_current(self, reason):
        return {"status": "already_stopped", "reason": reason}

    async def reconcile_restart(self, state, invocation_reason):
        return {"ready": True, "reconciliation_reason": invocation_reason}


@pytest.mark.asyncio
async def test_full_auto_accepts_exact_frozen_24_run_design(tmp_path: Path):
    executor = SyntheticMainExecutor()
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "collection_complete"
    assert state["accepted_count"] == 24
    assert executor.accepted == list(range(1, 25))
    assert sum(len(rows) for rows in executor.attempts.values()) == 24
    assert sum(96 for _ in executor.accepted) == 2304
    for odd in range(1, 25, 2):
        first = executor.attempts[odd][0]["allocation"]
        second = executor.attempts[odd + 1][0]["allocation"]
        assert second["flat_sequence"] == list(reversed(first["flat_sequence"]))
    assert executor.completion_reconciliations == 1


@pytest.mark.asyncio
async def test_full_auto_can_finish_24_safe_acquisitions_without_accepting(tmp_path: Path):
    executor = SyntheticProvisionalExecutor()
    controller = MainCollectionController(tmp_path, executor)

    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()

    assert executor.acquired == list(range(1, 25))
    assert executor.accepted == []
    assert state["state"] == "acquisition_complete_deferred_reconciliation"
    assert state["provisional_acquired_count"] == 24
    assert state["acquired_pending_sd_count"] == 24
    assert state["accepted_count"] == 0
    assert state["acceptance_cursor_slot"] == 1
    assert state["next_action"] == "reconcile_deferred_sd_qc_and_formal_acceptance"


@pytest.mark.asyncio
async def test_abort_mid_run_pauses_and_retries_same_frozen_slot(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=7)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    state = await controller.abort_current(operator_identity="investigator")
    assert state["state"] == "paused_by_operator"
    assert executor.accepted == list(range(1, 7))
    assert executor.attempts[7][0]["status"] == "ABORTED"
    executor.block_slot = None
    executor.release.set()
    await controller.continue_full_auto(operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "collection_complete"
    assert len(executor.attempts[7]) == 2
    assert executor.attempts[7][1]["first_epoch"] == 1
    assert executor.attempts[7][0]["allocation"] == executor.attempts[7][1]["allocation"]
    assert 8 in executor.accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase,reason_code",
    [
        ("preflight_impedance", "preflight_impedance_out_of_bounds"),
        ("preflight_impedance", "preflight_impedance_not_evaluable"),
        ("preflight_impedance", "impedance_method_not_approved"),
        ("preflight_impedance", "board_recovery_required"),
        ("preflight_impedance", "eeg_disconnected"),
        ("acquiring", "eeg_disconnected"),
        ("acquiring", "quest_adb_disconnected"),
        ("acquiring", "quest_refresh_verification_failed"),
        ("acquiring", "quest_required_acknowledgement_failed"),
        ("acquiring", "vr_manipulation_adherence_failed"),
        ("acquiring", "timing_integrity_failed"),
        ("acquiring", "sd_start_failed"),
        ("postflight_impedance", "postflight_impedance_out_of_bounds"),
        ("postflight_impedance", "postflight_impedance_not_evaluable"),
        ("postflight_impedance", "sd_stop_close_failed"),
        ("postflight_impedance", "sd_finalization_failed"),
        ("awaiting_sd", "sd_attach_match_failed"),
        ("running_operational_qc", "operational_qc_failed"),
    ],
)
async def test_every_required_gate_failure_blocks_next_slot(tmp_path: Path, phase: str, reason_code: str):
    executor = SyntheticMainExecutor(failure=(3, phase, reason_code))
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "paused_by_gate"
    assert executor.accepted == [1, 2]
    assert 4 not in executor.attempts
    assert state["pause_reason_code"] == reason_code


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preflight_impedance", "postflight_impedance"])
async def test_abort_at_pre_or_postflight_boundary_retries_same_slot(tmp_path: Path, phase: str):
    executor = SyntheticMainExecutor(block_slot=1, block_phase=phase)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    await controller.abort_current(operator_identity="investigator")
    assert controller.status()["state"] == "paused_by_operator"
    assert executor.accepted == []
    executor.block_slot = None
    executor.release.set()
    await controller.continue_full_auto(operator_identity="investigator")
    assert (await controller.wait())["state"] == "collection_complete"
    assert len(executor.attempts[1]) == 2


@pytest.mark.asyncio
async def test_storage_gate_rechecks_before_each_run(tmp_path: Path):
    executor = SyntheticMainExecutor(storage_fail_after=2)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "paused_by_gate"
    assert executor.accepted == [1, 2]
    assert 3 not in executor.attempts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["eeg_disconnected_between_runs", "unresolved_authority_contradiction"],
)
async def test_inter_run_authority_failure_blocks_reservation(tmp_path: Path, reason: str):
    executor = SyntheticMainExecutor(authority_failure_after=(2, reason))
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "paused_by_gate"
    assert executor.accepted == [1, 2]
    assert 3 not in executor.attempts
    assert reason in state["human_pause_reason"]


@pytest.mark.asyncio
async def test_unexpected_exception_fails_closed_without_next_slot(tmp_path: Path):
    executor = SyntheticMainExecutor(failure=(2, "acquiring", "unexpected_internal_exception"))
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    state = await controller.wait()
    assert state["state"] == "failed_internal"
    assert executor.accepted == [1]
    assert 3 not in executor.attempts


@pytest.mark.asyncio
async def test_single_run_records_one_pair_and_never_launches_the_next_pair(tmp_path: Path):
    # Pair interruption rule (PM ruling): single-slot mode never leaves a pair half recorded, so Run one pair
    # on a first (odd) Run records that pair's two Runs and stops; it never launches the next pair.
    executor = SyntheticMainExecutor()
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="single_run", operator_identity="investigator")
    state = await controller.wait()
    assert state["current_phase"] == "single_run_complete"
    assert executor.accepted == [1, 2]
    assert 3 not in executor.attempts


@pytest.mark.asyncio
async def test_duplicate_start_stop_and_two_clients_are_idempotent(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    first, second = await asyncio.gather(
        controller.start(mode="full_auto", operator_identity="tab-a"),
        controller.start(mode="full_auto", operator_identity="tab-b"),
    )
    await executor.started.wait()
    assert first["controller_session_id"] == second["controller_session_id"]
    stopped = await asyncio.gather(
        controller.abort_current(operator_identity="tab-a"),
        controller.abort_current(operator_identity="tab-b"),
    )
    assert all(row["state"] == "paused_by_operator" for row in stopped)
    assert len(executor.attempts[1]) == 1


@pytest.mark.asyncio
async def test_browser_disconnect_and_reload_do_not_own_progression(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=2)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="tab-a")
    await executor.started.wait()
    # Repeated GET-style reads and the absence of any client command neither
    # duplicate nor cancel the server task.
    snapshots = [controller.status() for _ in range(20)]
    assert all(row["controller_session_id"] == snapshots[0]["controller_session_id"] for row in snapshots)
    assert len(executor.attempts[2]) == 1
    executor.release.set()
    assert (await controller.wait())["state"] == "collection_complete"


@pytest.mark.asyncio
async def test_duplicate_continue_creates_exactly_one_replacement(tmp_path: Path):
    executor = SyntheticMainExecutor(failure=(1, "preflight_impedance", "preflight_impedance_not_evaluable"))
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    assert (await controller.wait())["state"] == "paused_by_gate"
    executor.failure = None
    first, second = await asyncio.gather(
        controller.continue_full_auto(operator_identity="tab-a"),
        controller.continue_full_auto(operator_identity="tab-b"),
    )
    assert first["controller_session_id"] == second["controller_session_id"]
    assert (await controller.wait())["state"] == "collection_complete"
    assert len(executor.attempts[1]) == 2


@pytest.mark.asyncio
async def test_restart_never_auto_resumes_and_continue_creates_no_duplicate(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    first = MainCollectionController(tmp_path, executor)
    await first.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    # A new process reads an active durable state and fails closed immediately.
    restarted = MainCollectionController(tmp_path, executor)
    assert restarted.status()["state"] == "restart_recovery_required"
    assert restarted.status()["unattended_continuation_armed"] is False
    await first.abort_current(operator_identity="restart-test")
    executor.block_slot = None
    executor.release.set()
    await restarted.continue_full_auto(operator_identity="investigator")
    await restarted.wait()
    assert len(executor.attempts[1]) == 2


@pytest.mark.asyncio
async def test_lightweight_endurance_soak_bounds_events_and_tasks(tmp_path: Path):
    # Ten complete nights exercise 240 Run transitions without raw EEG output.
    for cycle in range(10):
        executor = SyntheticMainExecutor()
        controller = MainCollectionController(tmp_path / f"cycle-{cycle}", executor)
        await controller.start(mode="full_auto", operator_identity="soak")
        assert (await controller.wait())["state"] == "collection_complete"
        assert controller._task is None or controller._task.done()
        event_lines = controller.events_path.read_text(encoding="utf-8").splitlines()
        assert len(event_lines) <= 2048
        assert executor.status_polls <= 26


def test_controller_has_no_scientific_result_adaptation():
    source = Path("eeg/acquisition/main_collection.py").read_text(encoding="utf-8").lower()
    for prohibited in (
        "p_value", "p-value", "spectral_peak", "target_power", "effect_estimate",
        "wilcoxon", "anova", "cluster_fdr", "lmm",
    ):
        assert prohibited not in source


def test_dedicated_api_namespace_and_required_durable_fields_are_wired(tmp_path: Path):
    routes = Path("eeg/routes_protocols.py").read_text(encoding="utf-8")
    for suffix in ("", "/start", "/continue", "/abort-current"):
        assert f'collection-controller{suffix}' in routes
    controller = MainCollectionController(tmp_path, SyntheticMainExecutor())
    state = controller.status()
    assert {
        "controller_session_id", "mode", "state", "created_at", "updated_at",
        "manually_started_by", "current_formal_slot", "current_run_id",
        "current_attempt_id", "accepted_count", "acquired_pending_sd_count",
        "current_phase", "last_successful_phase", "pause_reason_code",
        "human_pause_reason", "next_action", "unattended_continuation_armed",
        "controller_generation", "ownership_token", "event_provenance_ref",
    } <= set(state)
