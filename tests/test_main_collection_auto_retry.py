"""D-90: the automatic in-app retry on the LIVE Main path (``MainCollectionController``).

A live Main campaign never runs through ``CampaignOrchestrator`` (``eeg.routes_campaign``
routes ``purpose="main"`` to the Main collection controller), so these controller-level
tests are the proof for Main. Fake executor and fake recovery actions: no sleeping (the
sleep and the clock are injected), no hardware, no server.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from eeg import board as board_module
from eeg import campaign_auto_retry as car
from eeg.acquisition import FrozenAllocationRuntime
from eeg.acquisition.main_collection import MainCollectionController
from eeg.contracts.purpose import AcquisitionPurpose

pytestmark = pytest.mark.tier1

# D-113 (g): six further retries 10 minutes apart after the D-90 schedule.
SCHEDULE = [60.0, 120.0, 120.0, 180.0, 180.0, 180.0] + [600.0] * 6

#: How each cause reaches the Main controller today: a refused start (reason text from
#: the start route) or a system abort of the Run (the attempt's own abort reason).
MAIN_CAUSE_OUTCOMES = {
    car.SD_FILENAME_ACK_MISSING: {
        "status": "aborted",
        "abort_reason": "physical_acquisition_start_failed:Cyton SD filename acknowledgement was "
                        "missing; no filename was returned",
    },
    car.SD_CLOSE_ACK_MISSING: {
        "status": "aborted",
        # PR #663 risk 4: the normal end-of-Run SD close failure (no abort-path
        # ``physical_sd_close_failed`` marker -- that one needs a power cycle and is never retried).
        "abort_reason": "Cyton SD close acknowledgement is missing or unknown",
    },
    car.BOARD_CONFIGURATION_UNCONFIRMED: {
        "status": "start_failed", "reason_code": "main_run_start_failed",
        "reason": "Readiness refused: Board configuration not yet confirmed",
    },
    car.RADIO_LOCK: {
        "status": "aborted",
        "abort_reason": "RadioLinkRecoveryFailed: the radio lock did not clear after 2 bursts",
    },
    car.STREAM_LOSS: {
        "status": "aborted",
        "abort_reason": "stream_loss: EEG stream lost — switch the board off and on",
    },
    car.HEADSET_NOT_PREPARED: {
        "status": "start_failed", "reason_code": "headset_not_prepared",
        "reason": "Headset asleep. The headset could not be woken and re-verified before Run 2.",
    },
    car.IMMERSIVE_ENTRY_UNCONFIRMED: {
        "status": "aborted",
        "abort_reason": "physical_acquisition_start_failed:immersive_entry_unconfirmed: the headset "
                        "could not be confirmed lit and in VR after 3 attempts.",
    },
    car.CYTON_MODE_UNPROVEN: {
        "status": "start_failed", "reason_code": "main_run_start_failed",
        "reason": "eeg_preflight: Hardware marker/AUX check failed: Cyton pre-command mode query did "
                  "not prove default mode -- marker never observed.",
    },
    # PM 6579351939 item 3: a non-evaluable pre-flight impedance (no channel named).
    car.IMPEDANCE_NON_EVALUABLE: {
        "status": "aborted",
        "abort_reason": "Pre-flight impedance failed the declared input-specific policy: Impedance "
                        "measurement is non-evaluable; preserve evidence and recover the known channel "
                        "configuration before retrying; Exactly 16 valid phantom channels are required",
    },
    # D-113 (f): the four headset-timing stops.
    car.VR_ACK_TIMEOUT: {"status": "aborted", "abort_reason": "VR visual ACK timed out for c12"},
    car.QUEST_REFRESH_NOT_VERIFIED: {
        "status": "aborted", "abort_reason": "Quest refresh timed_out for c12: browser_evidence_timeout",
    },
    car.BOUNDARY_OVER_LIMIT: {
        "status": "aborted", "abort_reason": "compact changed-rate boundary exceeded 21.551s",
    },
    car.ADHERENCE_STOP: {
        "status": "aborted",
        "abort_reason": "Versioned Quest retained-adherence escalation requested run abort",
    },
}


class MainExec:
    """One outcome queue per formal slot; an empty queue means the slot is accepted."""

    def __init__(self) -> None:
        self.allocation = FrozenAllocationRuntime()
        self.accepted: list[int] = []
        self.attempts: dict[int, list[dict]] = {}
        self.queues: dict[int, list[dict]] = {}
        self.live_rail = {"status": "clear", "channels": []}
        self.reconcile_reasons: list[str] = []
        self.reconcile_ready = True
        self.on_slot = None

    def invalidate_boundary(self, reason):
        pass

    async def authority_status(self):
        slot = next((n for n in range(1, 25) if n not in self.accepted), None)
        return {
            "status": "ready", "start_allowed": slot is not None, "blocking_reasons": [],
            "current_slot": slot, "accepted_runs": len(self.accepted), "storage_ready": True,
            "live_rail_safety": dict(self.live_rail),
        }

    async def execute_slot(self, slot, stop_requested, phase_changed):
        number = len(self.attempts.setdefault(slot, [])) + 1
        attempt = {
            "run_id": f"run_{slot:03d}", "attempt_id": f"attempt_{number:02d}",
            "allocation": self.allocation.execution_snapshot(slot, AcquisitionPurpose.MAIN_EXPERIMENT),
            "first_epoch": 1,
        }
        self.attempts[slot].append(attempt)
        if self.on_slot is not None:
            await self.on_slot(slot, stop_requested)
        await phase_changed("acquiring", {"current_run_id": attempt["run_id"]})
        if stop_requested.is_set():
            attempt["status"] = "ABORTED"
            return {**attempt, "status": "aborted"}
        queue = self.queues.get(slot) or []
        if queue:
            outcome = dict(queue.pop(0))
            attempt["status"] = "ABORTED" if outcome["status"] == "aborted" else "FAILED"
            return {**attempt, **outcome}
        attempt["status"] = "ACCEPTED"
        self.accepted.append(slot)
        return {**attempt, "status": "accepted", "accepted_count": len(self.accepted)}

    async def abort_current(self, reason):
        return {"status": "aborted", "reason": reason}

    async def reconcile_restart(self, state, invocation_reason):
        self.reconcile_reasons.append(invocation_reason)
        if not self.reconcile_ready:
            return {"ready": False, "reason_code": "hardware_transaction_still_active",
                    "reason": "Wait for the supported hardware transaction to restore before continuing."}
        return {"ready": True}


class Actions:
    """Fake recovery: each call pops a planned step; "ok" re-arms and continues Main."""

    def __init__(self, plan=None) -> None:
        self.plan = list(plan or [])
        self.calls: list[str] = []
        self.purposes: list[str] = []
        self.controller: MainCollectionController | None = None

    async def recover(self, *, cause, campaign, should_continue):
        self.calls.append(cause)
        self.purposes.append(campaign.get("purpose"))
        step = self.plan.pop(0) if self.plan else "ok"
        if isinstance(step, dict):
            return dict(step)
        if step == "ok":
            try:
                await self.controller.continue_full_auto(operator_identity="campaign_auto_retry")
            except RuntimeError as exc:
                return {"resumed": False, "needs_human": True, "reason": str(exc), "steps": []}
            return {"resumed": True, "steps": [{"step": "rearm", "status": "armed_and_resumed"}]}
        if step == "contact":
            return {"resumed": False, "contact_qc_failure": True,
                    "reason": "contact check failed: CH05 above 500 kOhm", "steps": []}
        return {"resumed": False, "reason": "board did not answer", "steps": []}


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.waits: list[float] = []
        self.gate: asyncio.Event | None = None

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if self.gate is not None:
            await self.gate.wait()
        self.now += seconds
        await asyncio.sleep(0)


def _build(tmp_path: Path, plan=None, *, gate=False, executor=None, **policy_kwargs):
    executor = executor or MainExec()
    actions = Actions(plan)
    clock = Clock()
    if gate:
        clock.gate = asyncio.Event()
    # D-120's 30-minute limit has its own tests (test_d120_*); these exercise the 12-retry schedule.
    policy_kwargs.setdefault("retry_time_limit_s", float("inf"))
    policy_kwargs.setdefault("same_failure_stop", False)
    policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0,
                                 **policy_kwargs)
    controller = MainCollectionController(tmp_path, executor, auto_retry=policy)
    actions.controller = controller
    return controller, executor, actions, clock


async def _until(predicate, limit=2000):
    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never reached")


# ----------------------------------------------------------- recovers on schedule
# Pair interruption rule: the failing slot in these tests is a FIRST (odd) Run, which is re-run alone. These
# synthetic executors have no attempt registry, so a failure on a second Run would (correctly) fail closed;
# the second-Run case with a real registry is in tests/test_d117_pair_restart_main.py.
#: D-92: every cause is retried for Main, a stream loss included (review R5's exclusion is
#: gone: the recovery reconnects and runs the between-sittings contact check).
MAIN_RETRIED_CAUSES = list(MAIN_CAUSE_OUTCOMES)


@pytest.mark.parametrize("cause", MAIN_RETRIED_CAUSES)
@pytest.mark.parametrize("succeeds_on", [1, 6, 12])
def test_main_retries_each_cause_on_the_d90_schedule(tmp_path, cause, succeeds_on):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, plan=["fail"] * (succeeds_on - 1))
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[cause])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor, actions, clock

    final, executor, actions, clock = asyncio.run(scenario())
    assert final["state"] == "collection_complete" and final["accepted_count"] == 24
    assert clock.waits == SCHEDULE[:succeeds_on]
    assert actions.calls == [cause] * succeeds_on
    assert set(actions.purposes) == {"main"}  # the retry re-arms as Main, never as technical validation
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed"] * (succeeds_on - 1) + ["resumed"]
    assert final["auto_retry_pending"] is None
    assert len(executor.attempts[3]) == 2  # the failed slot is retried once, as a new attempt


def test_main_a_persistent_cause_pauses_for_a_person_after_the_sixth_retry(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, plan=["fail"] * 12)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor, actions, clock

    final, executor, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    assert clock.waits == SCHEDULE and len(actions.calls) == 12
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed"] * 12 + ["exhausted"]
    assert final["human_pause_reason"].endswith(
        "Automatic recovery stopped: automatic recovery was tried 12 times and did not succeed. It needs you now.")
    assert "radio lock" in final["human_pause_reason"]
    assert executor.accepted == [1, 2]


def test_main_a_slot_failing_again_after_each_resume_counts_toward_the_same_six(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING if i % 2 == 0 else car.STREAM_LOSS])
            for i in range(13)]  # D-120: the same failure twice in a row would stop the retries
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor, clock

    final, executor, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    assert clock.waits == SCHEDULE
    assert len(executor.attempts[3]) == 13
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed"] * 12 + ["exhausted"]


def test_main_an_accepted_slot_resets_the_retry_count(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[1] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), clock

    final, clock = asyncio.run(scenario())
    assert final["state"] == "collection_complete"
    assert clock.waits == [60.0, 60.0]


# ------------------------------------------- acceptance / slot / pair unchanged
def test_main_slot_allocation_and_acceptance_are_identical_with_and_without_a_retry(tmp_path):
    async def run(root, failing):
        controller, executor, actions, clock = _build(root)
        if failing:
            executor.queues[5] = [dict(MAIN_CAUSE_OUTCOMES[car.SD_CLOSE_ACK_MISSING])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor

    plain, plain_exec = asyncio.run(run(tmp_path / "plain", False))
    retried, retried_exec = asyncio.run(run(tmp_path / "retried", True))
    assert plain_exec.accepted == retried_exec.accepted == list(range(1, 25))
    for slot in range(1, 25):
        assert retried_exec.attempts[slot][-1]["allocation"] == plain_exec.attempts[slot][-1]["allocation"]
    # the retried slot: same frozen allocation, from epoch 1, as a new attempt; nothing skipped
    assert retried_exec.attempts[5][0]["allocation"] == retried_exec.attempts[5][1]["allocation"]
    assert retried_exec.attempts[5][1]["first_epoch"] == 1
    for key in ("accepted_count", "pair_recollection_count", "current_formal_slot", "state"):
        assert plain[key] == retried[key]


# --------------------------------------------------------------- never retried
@pytest.mark.parametrize("outcome", [
    {"status": "gate_failed", "reason_code": "preflight_impedance_out_of_bounds",
     "reason": "pre-flight contact check failed: impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit"},
    {"status": "aborted", "abort_reason": "post-flight contact failed on CH07 (lead-off), stream lost"},
    {"status": "boundary_blocked", "reason_code": "boundary_contact_blocked",
     "reason": "The last boundary contact scan failed (channels ['CH04']); EEG stream lost"},
    {"status": "gate_failed", "reason_code": "live_wireless_rail_present",
     "reason": "Live Wireless amplifier rail is still present; stream lost"},
    {"status": "gate_failed", "reason_code": "attempt_aborted",
     "reason": "Current attempt stopped in fail-closed state ABORTED."},
])
def test_main_never_retries_contact_rail_block_or_unnamed_causes(tmp_path, outcome):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(outcome)]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] in ("paused_by_gate", "paused_by_operator")
    assert actions.calls == [] and clock.waits == []
    assert final["auto_retries"] == [] and final["auto_retry_pending"] is None


def test_main_a_live_rail_trip_is_never_retried(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)

        async def on_slot(slot, stop_requested):
            if slot == 3:
                await controller.trip_live_rail({
                    "acquisition_purpose": "MAIN_EXPERIMENT", "signal_state": "NORMAL_EEG",
                    "reason_code": "live_wireless_rail_detected", "channels": ["CH02"], "formal_slot": 3,
                })

        executor.on_slot = on_slot
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    assert final["pause_reason_code"] == "live_wireless_rail_detected"
    assert actions.calls == [] and clock.waits == [] and final["auto_retries"] == []


def test_main_an_operator_abort_and_a_pause_after_run_are_never_retried(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()

        async def on_slot(slot, stop_requested):
            if slot == 3:
                started.set()
                while not stop_requested.is_set() and not release.is_set():
                    await asyncio.sleep(0)

        executor.on_slot = on_slot
        await controller.start(mode="full_auto", operator_identity="investigator")
        await started.wait()
        aborted = await controller.abort_current(operator_identity="investigator")
        executor.on_slot = None
        await controller.continue_full_auto(operator_identity="investigator")
        await controller.request_pause_after_pair()
        paused = await controller.wait()
        return aborted, paused, actions, clock

    aborted, paused, actions, clock = asyncio.run(scenario())
    assert aborted["state"] == "paused_by_operator" and aborted["pause_reason_code"] == "operator_abort"
    assert paused["pause_reason_code"] == "operator_pause_after_pair"
    assert actions.calls == [] and clock.waits == [] and paused["auto_retries"] == []


def test_main_a_contact_failure_during_recovery_stops_the_retries(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, plan=["contact"])
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), clock

    final, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate" and clock.waits == [60.0]
    assert [e["outcome"] for e in final["auto_retries"]] == ["stopped_contact_qc_failure"]
    assert "Re-gel the named electrode and press Resume" in final["human_pause_reason"]


def test_main_a_retry_whose_own_resume_pauses_again_stops_for_a_person(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        executor.reconcile_ready = False
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    assert final["pause_reason_code"] == "hardware_transaction_still_active"
    assert len(actions.calls) == 1
    assert [e["outcome"] for e in final["auto_retries"]] == ["needs_human"]
    assert "It needs you now." in final["human_pause_reason"]


# ------------------------------------------------- operator action cancels it
@pytest.mark.parametrize("action", ["abort", "pause_after_run", "continue"])
def test_main_operator_action_cancels_a_waiting_retry(tmp_path, action):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller.status().get("auto_retry_pending") is not None and clock.waits)
        waiting = controller.status()
        if action == "abort":
            await controller.abort_current(operator_identity="investigator")
        elif action == "pause_after_run":
            await controller.request_pause_after_pair()
        else:
            await controller.continue_full_auto(operator_identity="investigator")
        clock.gate.set()
        return waiting, await controller.wait(), actions

    waiting, final, actions = asyncio.run(scenario())
    assert "automatic retry 1 of 12" in waiting["human_pause_reason"]
    assert actions.calls == []
    entry = final["auto_retries"][-1]
    assert entry["outcome"] == "cancelled"
    assert entry["reason"] == {"abort": "operator_abort", "pause_after_run": "operator_pause_after_pair",
                               "continue": "operator_resume"}[action]
    assert final["auto_retry_pending"] is None
    if action == "continue":
        assert final["state"] == "collection_complete" and final["auto_retry_streak"] == 0
    else:
        assert final["state"] == "paused_by_gate"
        assert "automatic retry" not in final["human_pause_reason"]  # the pause is the operator's again


# --------------------------------------------- persisted; never survives restart
def test_main_retry_ledger_is_persisted_and_a_pending_retry_never_survives_a_restart(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.SD_CLOSE_ACK_MISSING])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller.status().get("auto_retry_pending") is not None and clock.waits)
        on_disk = json.loads(controller.state_path.read_text(encoding="utf-8"))
        # "the process dies": a new controller on the same data root, the old task abandoned
        controller._retry_task.cancel()
        reloaded_clock = Clock()
        reloaded_actions = Actions()
        policy = car.AutoRetryPolicy(reloaded_actions, sleep=reloaded_clock.sleep, clock=reloaded_clock.time)
        reloaded = MainCollectionController(tmp_path, executor, auto_retry=policy)
        await asyncio.sleep(0)
        return on_disk, reloaded.status(), reloaded_actions, reloaded_clock

    on_disk, status, actions, clock = asyncio.run(scenario())
    assert on_disk["auto_retry_pending"]["retry_number"] == 1
    assert on_disk["auto_retry_pending"]["cause"] == car.SD_CLOSE_ACK_MISSING
    assert status["auto_retry_pending"] is None
    assert status["auto_retries"][-1]["outcome"] == "cancelled"
    assert status["auto_retries"][-1]["reason"] == "backend_restarted"
    assert status["state"] == "paused_by_gate"
    assert "automatic retry" not in status["human_pause_reason"]
    assert actions.calls == [] and clock.waits == []  # a new sitting needs a person
    ledger = car.read_ledger(tmp_path)
    # (the abandoned old task also records its own cancel: the restart entry is what matters)
    restarted = [e for e in ledger if e["reason"] == "backend_restarted"]
    assert len(restarted) == 1 and restarted[0]["purpose"] == "main"


def test_main_retry_ledger_is_written_for_every_retry(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, plan=["fail"])
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait()

    final = asyncio.run(scenario())
    ledger = car.read_ledger(tmp_path)
    assert [e["outcome"] for e in ledger] == ["recovery_failed", "resumed"]
    assert all(e["purpose"] == "main" for e in ledger)
    assert [e["wait_s"] for e in ledger] == [60.0, 120.0]
    assert final["auto_retries"] == [{k: v for k, v in e.items() if k not in ("schema", "purpose", "campaign_started_at")}
                                     for e in ledger]


def test_main_without_a_policy_never_retries_and_a_system_abort_names_its_own_cause(tmp_path):
    async def scenario():
        executor = MainExec()
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING])]
        controller = MainCollectionController(tmp_path, executor)
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait()

    final = asyncio.run(scenario())
    # A Run the system aborted (no operator Stop, no live-rail latch) is a gate pause with
    # the attempt's own abort reason -- not presented as an operator abort.
    assert final["state"] == "paused_by_gate" and final["pause_reason_code"] == "run_aborted"
    assert "SD filename acknowledgement" in final["human_pause_reason"]
    assert final["auto_retries"] == []


def test_main_an_aborted_run_without_an_abort_reason_still_pauses_as_an_operator_abort(tmp_path):
    async def scenario():
        executor = MainExec()
        executor.queues[3] = [{"status": "aborted"}]
        controller, _e, actions, clock = _build(tmp_path, executor=executor)
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused_by_operator" and final["pause_reason_code"] == "operator_abort"
    assert actions.calls == []


# ------------------------------------------------------ F4: cause decisions
def test_f4_the_board_mode_query_text_is_the_classifier_constant():
    source = Path(board_module.__file__).read_text(encoding="utf-8")
    assert "Cyton pre-command mode query did not prove default mode" in source
    assert car._MODE_UNPROVEN_TEXT in source.lower()


def test_f4_main_inter_run_fence_mode_not_default_is_a_retried_cyton_mode_cause(tmp_path):
    """Decision (D-90): the Main inter-run fence failing because the Cyton was not proven in
    default mode before the next Run (``next_cyton_pre_marker_mode_not_default``) is the same
    software-side board state as the long-pause Arm refusal, so it is retried as
    CYTON_MODE_UNPROVEN; the Run never started, nothing is accepted or skipped."""

    assert car.classify_retry_cause("next_cyton_pre_marker_mode_not_default",
                                    "next_cyton_pre_marker_mode_not_default") == car.CYTON_MODE_UNPROVEN

    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[5] = [{"status": "start_failed", "reason_code": "next_cyton_pre_marker_mode_not_default",
                               "reason": "Inter-Run fence: next_cyton_pre_marker_mode_not_default"}]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions

    final, actions = asyncio.run(scenario())
    assert actions.calls == [car.CYTON_MODE_UNPROVEN]
    assert final["state"] == "collection_complete"


def test_f3_the_waiting_text_for_the_mode_cause_says_the_arm_attempts_are_refilled(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.CYTON_MODE_UNPROVEN])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller.status().get("auto_retry_pending") is not None and clock.waits)
        text = controller.status()["human_pause_reason"]
        await controller.abort_current(operator_identity="investigator")
        clock.gate.set()
        await controller.wait()
        return text

    text = asyncio.run(scenario())
    assert "refills the 3 pre-run checks attempts" in text and "pair state and the slot are kept" in text
    # OLD -> SUCCESSOR (B phase 7a rewording): was "at most 12 Arm resets and 12 Arms"
    assert "at most 12 resets and 12 runs of the pre-run checks" in text
    # OLD -> SUCCESSOR (B phase 7a rewording): was "uses one of the 3 Arm attempts" not in text
    assert "uses one of its 3 attempts" not in text
