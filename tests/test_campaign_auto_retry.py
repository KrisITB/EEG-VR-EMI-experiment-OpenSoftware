"""Automatic in-app retry with backoff at Run transitions (technical validation).

Orchestrator-level tests on a fake executor and fake recovery actions: no sleeping
(the sleep and the clock are injected), no hardware, no server.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from eeg import campaign_attempt_table, campaign_auto_retry as car
from eeg.campaign import CampaignOrchestrator, CampaignStateError, PLACEMENT_CONFIRMATION_REQUIRED

pytestmark = pytest.mark.tier1

# Realistic reason text, as the system writes it today.
CAUSE_OUTCOMES = {
    car.SD_FILENAME_ACK_MISSING: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "physical_acquisition_start_failed:Cyton SD filename acknowledgement was missing; "
                  "no filename was returned",
    },
    car.SD_CLOSE_ACK_MISSING: {
        "status": "aborted", "reason_code": "run_aborted",
        # PR #663 risk 4: the normal end-of-Run SD close failure (no abort-path
        # ``physical_sd_close_failed`` marker -- that one needs a power cycle and is never retried).
        "reason": "Cyton SD close acknowledgement is missing or unknown",
    },
    car.BOARD_CONFIGURATION_UNCONFIRMED: {
        "status": "failed", "reason_code": "run_start_refused",
        "reason": "Readiness refused: Board configuration not yet confirmed",
    },
    car.RADIO_LOCK: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "RadioLinkRecoveryFailed: the radio lock did not clear after 2 bursts",
    },
    car.STREAM_LOSS: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "stream_loss: EEG stream lost — switch the board off and on "
                  "(board stopped responding, most likely battery or radio)",
    },
    car.HEADSET_NOT_PREPARED: {
        "status": "failed", "reason_code": "headset_not_prepared",
        "reason": "Headset asleep. The headset could not be woken and re-verified before Run 2; "
                  "Connect both devices (Preparation step 2), then press Resume.",
    },
    car.IMMERSIVE_ENTRY_UNCONFIRMED: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "physical_acquisition_start_failed:immersive_entry_unconfirmed: the headset could not "
                  "be confirmed lit and in VR after 3 attempts. Checked: ... this Run attempt's "
                  "pre-baseline and pre-flight contact check are kept with the aborted attempt.",
    },
    # D-90: the long-pause Arm refusal (eeg preflight, eeg.board establish_stopped_marker_mode).
    car.CYTON_MODE_UNPROVEN: {
        "status": "failed", "reason_code": "run_start_refused",
        "reason": "eeg_preflight: Hardware marker/AUX check failed: Cyton pre-command mode query did "
                  "not prove default mode -- marker never observed. Board left in unknown mode; "
                  "stream stopped.",
    },
    # PM 6579351939 item 3: the 2026-11-02 Run 21 attempt 2 pre-flight abort (no channel named).
    car.IMPEDANCE_NON_EVALUABLE: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "Pre-flight impedance failed the declared input-specific policy: Impedance measurement "
                  "is non-evaluable; preserve evidence and recover the known channel configuration before "
                  "retrying; Exactly 16 valid phantom channels are required",
    },
    # D-113 (f): the four headset-timing stops, with the conductor's / boundary's own raise texts.
    car.VR_ACK_TIMEOUT: {
        "status": "aborted", "reason_code": "run_aborted", "reason": "VR visual ACK timed out for c12",
    },
    car.QUEST_REFRESH_NOT_VERIFIED: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "Quest refresh timed_out for c12: browser_evidence_timeout",
    },
    car.BOUNDARY_OVER_LIMIT: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "compact changed-rate boundary exceeded 21.551s",
    },
    car.ADHERENCE_STOP: {
        "status": "aborted", "reason_code": "run_aborted",
        "reason": "Versioned Quest retained-adherence escalation requested run abort",
    },
}

#: What the retry's own re-arm reports when the Arm refuses after a long pause (D-90).
LONG_PAUSE_ARM_REFUSAL = {
    "resumed": False,
    "reason": "eeg_preflight: Hardware marker/AUX check failed: Cyton pre-command mode query did not "
              "prove default mode -- marker never observed. Board left in unknown mode; stream stopped.",
    "steps": [{"step": "rearm", "status": "arm_failed"}],
}

CONTACT_FAILURE = {
    "status": "aborted", "reason_code": "run_aborted",
    "reason": "pre-flight contact check failed: impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
}


class Executor:
    """One outcome queue per Run index; an empty queue means the Run completes."""

    def __init__(self) -> None:
        self.executed: list[int] = []
        self.queues: dict[int, list[dict]] = {}
        self.block = None
        self.on_run = None

    def invalidate_boundary(self, reason):
        pass

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        if self.on_run is not None:
            self.on_run(run_index)
        queue = self.queues.get(run_index) or []
        if queue:
            return {"run_id": f"run-{run_index:02d}-{len(self.executed)}", **queue.pop(0)}
        return {"status": "completed", "run_id": f"run-{run_index:02d}-{len(self.executed)}"}

    def boundary_block(self):
        return self.block

    def last_boundary_verdict(self):
        return {"passed": True}

    def pair_state(self):
        return "run_collection"

    async def resume_pair_state(self):
        return {}

    async def restart_pair_state(self):
        return {}

    async def abort_current(self, reason):
        pass


class Actions:
    """Fake recovery: each call pops a planned result; "ok" re-arms (continues the campaign)."""

    def __init__(self, plan=None) -> None:
        self.plan = list(plan or [])
        self.calls: list[str] = []
        self.orchestrator: CampaignOrchestrator | None = None

    async def recover(self, *, cause, campaign, should_continue):
        self.calls.append(cause)
        step = self.plan.pop(0) if self.plan else "ok"
        if isinstance(step, dict):
            return dict(step)
        if step == "ok":
            await self.orchestrator.continue_after_arm(operator_identity="auto")
            return {"resumed": True, "steps": [{"step": "rearm", "status": "armed"}]}
        if step == "contact":
            return {"resumed": False, "contact_qc_failure": True,
                    "reason": "contact check failed: CH05 above 500 kOhm",
                    "steps": [{"step": "rearm", "status": "contact_failed"}]}
        return {"resumed": False, "reason": "board did not answer", "steps": [{"step": "recover_board", "status": "failed"}]}


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.waits: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def _build(tmp_path: Path, plan=None, **kwargs):
    executor = Executor()
    actions = Actions(plan)
    clock = Clock()
    waits_kw = {"waits_s": kwargs.pop("waits_s")} if "waits_s" in kwargs else {}
    policy = car.AutoRetryPolicy(actions, sleep=kwargs.pop("sleep", clock.sleep), clock=clock.time, **waits_kw,
                                 cancel_wait_s=kwargs.pop("cancel_wait_s", 5.0),
                                 # D-120's 30-minute limit has its own tests (test_d120_*); these
                                 # tests exercise the 12-retry schedule on its own.
                                 retry_time_limit_s=kwargs.pop("retry_time_limit_s", float("inf")),
                                 same_failure_stop=kwargs.pop("same_failure_stop", False))
    orch = CampaignOrchestrator(tmp_path, executor, auto_retry=policy, **kwargs)
    actions.orchestrator = orch
    return orch, executor, actions, clock


# ------------------------------------------------------------- classification
@pytest.mark.parametrize("cause", list(CAUSE_OUTCOMES))
def test_each_cause_is_classified(cause):
    outcome = CAUSE_OUTCOMES[cause]
    assert car.classify_retry_cause(outcome["reason_code"], outcome["reason"]) == cause


@pytest.mark.parametrize("code, reason", [
    ("run_aborted", CONTACT_FAILURE["reason"]),
    ("run_aborted", "post-flight contact failed on CH07 (lead-off)"),
    ("boundary_contact_blocked", "EEG stream lost"),
    ("operator_abort", "stream_loss"),
    ("run_aborted", "operator_stop: The campaign was stopped by the operator."),
    ("run_failed", "Something nobody has named."),
])
def test_never_retried(code, reason):
    assert car.classify_retry_cause(code, reason) is None


# PM amendment 6564758682, human researcher 2026-11-01: 1 x 60 s, 2 x 120 s, 3 x 180 s.
# D-113 (g): six further retries 10 minutes apart after the D-90 schedule.
SCHEDULE = [60.0, 120.0, 120.0, 180.0, 180.0, 180.0] + [600.0] * 6


def test_the_schedule_is_one_named_constant_of_six_waits_totalling_840_s():
    assert list(car.RETRY_WAITS_S) == SCHEDULE
    assert car.MAX_AUTO_RETRIES == 12 and sum(car.RETRY_WAITS_S) == 840.0 + 3600.0
    assert car.AutoRetryPolicy(object()).waits_s == car.RETRY_WAITS_S


# ------------------------------------------------- retries succeed on 1st..6th
# The pair interruption rule: a retry after the FIRST Run of a pair (Run 3) fails re-runs that Run alone; a retry
# after the SECOND Run (Run 4) fails re-runs the whole pair 3-4. Both are covered for every cause.
_RETRIED_RUNS = {3: [1, 2, 3, 3, 4], 4: [1, 2, 3, 4, 3, 4]}


@pytest.mark.parametrize("failing_run", sorted(_RETRIED_RUNS))
@pytest.mark.parametrize("cause", list(CAUSE_OUTCOMES))
@pytest.mark.parametrize("succeeds_on", [1, 2, 3, 4, 5, 6])
def test_each_cause_recovers_on_every_retry_up_to_the_sixth(tmp_path, cause, succeeds_on, failing_run):
    plan = ["fail"] * (succeeds_on - 1)
    waits = SCHEDULE[:succeeds_on]
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=plan)
        executor.queues[failing_run] = [dict(CAUSE_OUTCOMES[cause])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        final = await orch.wait()
        return final, executor, actions, clock

    final, executor, actions, clock = asyncio.run(scenario())
    assert final["state"] == "complete" and final["completed_runs"] == 4
    assert clock.waits == waits
    assert actions.calls == [cause] * len(waits)
    assert executor.executed == _RETRIED_RUNS[failing_run]  # a new attempt of the Run, or of the whole pair
    outcomes = [e["outcome"] for e in final["auto_retries"]]
    assert outcomes == ["recovery_failed"] * (len(waits) - 1) + ["resumed"]
    assert [e["wait_s"] for e in final["auto_retries"]] == waits
    assert all(e["cause"] == cause for e in final["auto_retries"])
    assert final["auto_retry_pending"] is None


def test_a_persistent_cause_pauses_for_a_person_after_the_sixth_retry(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["fail"] * 12)
        executor.queues[3] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]  # a first Run: re-run alone
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused" and final["completed_runs"] == 2
    assert clock.waits == SCHEDULE
    assert len(actions.calls) == 12
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed"] * 12 + ["exhausted"]
    assert final["auto_retry_pending"] is None
    assert final["next_action"] == "resume"
    assert "needs you" in final["human_pause_reason"]


def test_a_run_that_fails_again_after_each_resume_counts_toward_the_same_six(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING if i % 2 == 0 else car.STREAM_LOSS])
            for i in range(13)]  # D-120: the same failure twice in a row would stop the retries
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), executor, clock

    final, executor, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert clock.waits == SCHEDULE
    assert executor.executed == [1, 2] + [3] * 13
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed"] * 12 + ["exhausted"]


def test_a_completed_run_resets_the_retry_count(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=2)
        return await orch.wait(), clock

    final, clock = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert clock.waits == [60.0, 60.0]  # each failure is a retry 1, not 1 then 2


# ----------------------------------------------------------------- never retried
def test_a_contact_qc_failure_naming_channels_is_not_retried(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[2] = [dict(CONTACT_FAILURE)]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert actions.calls == [] and clock.waits == []
    assert final["auto_retries"] == []


def test_a_boundary_contact_block_is_not_retried(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        outcome = dict(CAUSE_OUTCOMES[car.STREAM_LOSS])

        def on_run(index):
            if index == 2:
                executor.block = {"channels": ["CH04"], "rule": "postflight_policy", "campaign_id": "x"}

        executor.on_run = on_run
        executor.queues[2] = [outcome]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert actions.calls == []


def test_a_contact_failure_during_recovery_stops_the_retries(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["contact"])
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert clock.waits == [60.0] and len(actions.calls) == 1
    assert [e["outcome"] for e in final["auto_retries"]] == ["stopped_contact_qc_failure"]
    assert "Re-gel the named electrode and press Resume" in final["human_pause_reason"]


# --------------------------------------- D-90: Main uses the same automatic retry
# D-90 (human researcher, 2026-11-02): Main campaigns use the same automatic in-app retry
# as technical validation; a contact check naming channels is never retried; acceptance,
# slot-repeat and pair-repeat rules unchanged.
def test_d90_main_retries_on_the_six_wait_schedule_then_pauses_for_a_person(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["fail"] * 12)
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused" and final["purpose"] == "main"
    assert clock.waits == SCHEDULE
    assert actions.calls == [car.STREAM_LOSS] * 12
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed"] * 12 + ["exhausted"]
    assert final["auto_retry_pending"] is None and final["next_action"] == "resume"
    # pm343: a give-up after a stream loss also says EEG was set to Off, with the next step.
    assert ("Automatic recovery stopped: automatic recovery was tried 12 times and did not succeed. "
            + car.STREAM_LOSS_GIVE_UP_EEG_OFF_TEXT + " It needs you now.") in final["human_pause_reason"]


def test_d90_main_recovers_and_continues_the_same_campaign(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["fail", "ok"])
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.SD_CLOSE_ACK_MISSING])]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), executor, clock

    final, executor, clock = asyncio.run(scenario())
    assert final["state"] == "complete" and final["completed_runs"] == 24
    assert clock.waits == [60.0, 120.0]
    assert executor.executed[:3] == [1, 1, 2]  # the failed Run is re-run once, as a new attempt
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed", "resumed"]


def test_d90_main_never_retries_a_contact_failure_naming_channels(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[1] = [dict(CONTACT_FAILURE)]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused" and final["purpose"] == "main"
    assert actions.calls == [] and clock.waits == []
    assert final["auto_retries"] == []


def test_d90_main_stops_retrying_when_a_contact_check_during_recovery_names_channels(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["contact"])
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert clock.waits == [60.0] and len(actions.calls) == 1
    assert [e["outcome"] for e in final["auto_retries"]] == ["stopped_contact_qc_failure"]
    assert "Re-gel the named electrode and press Resume" in final["human_pause_reason"]


def test_d90_main_boundary_contact_block_is_not_retried(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)

        def on_run(index):
            if index == 1:
                executor.block = {"channels": ["CH04"], "rule": "postflight_policy", "campaign_id": "x"}

        executor.on_run = on_run
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused" and actions.calls == []


@pytest.mark.parametrize("text", [
    "pre-flight contact check failed: impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit; "
    "Cyton pre-command mode query did not prove default mode -- marker never observed.",
    "eeg_preflight: contact CH09 lead-off; Cyton pre-command mode query did not prove default mode",
])
def test_d90_a_contact_failure_naming_channels_wins_over_the_mode_refusal(text):
    assert car.classify_retry_cause("run_start_refused", text) is None


# ---------------------------- D-90: the long-pause Arm refusal is a retried cause
@pytest.mark.parametrize("purpose, run_count", [("main", None), ("hardware_system_test", 4)])
def test_d90_a_long_pause_arm_refusal_is_retried_with_the_mode_recovery(tmp_path, purpose, run_count):
    """The retry's own re-arm is refused after its wait ("did not prove default mode"):
    the next retry recovers from THAT (Arm restart + configuration recovery)."""

    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=[LONG_PAUSE_ARM_REFUSAL, "ok"])
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.HEADSET_NOT_PREPARED])]
        await orch.start(purpose=purpose, run_count=run_count)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert actions.calls == [car.HEADSET_NOT_PREPARED, car.CYTON_MODE_UNPROVEN]
    assert clock.waits == [60.0, 120.0]
    assert [e["cause"] for e in final["auto_retries"]] == [car.HEADSET_NOT_PREPARED, car.CYTON_MODE_UNPROVEN]
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed", "resumed"]


@pytest.mark.parametrize("purpose, run_count", [("main", None), ("hardware_system_test", 4)])
def test_d90_a_persistent_long_pause_arm_refusal_exhausts_to_a_person(tmp_path, purpose, run_count):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=[LONG_PAUSE_ARM_REFUSAL] * 12)
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose=purpose, run_count=run_count)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused" and final["completed_runs"] == 0
    assert clock.waits == SCHEDULE
    assert actions.calls == [car.STREAM_LOSS] + [car.CYTON_MODE_UNPROVEN] * 11
    assert [e["outcome"] for e in final["auto_retries"]] == ["recovery_failed"] * 12 + ["exhausted"]
    assert final["auto_retries"][-1]["cause"] == car.CYTON_MODE_UNPROVEN
    assert ("Automatic recovery stopped: automatic recovery was tried 12 times and did not succeed. "
            "It needs you now.") in final["human_pause_reason"]


def test_d90_a_run_that_fails_with_the_mode_refusal_is_retried(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.CYTON_MODE_UNPROVEN])]
        await orch.start(purpose="main", run_count=None)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "complete" and actions.calls == [car.CYTON_MODE_UNPROVEN]


def test_d90_an_unrelated_failed_recovery_keeps_its_cause(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["fail", "ok"])
        executor.queues[1] = [dict(CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await orch.start(purpose="hardware_system_test", run_count=2)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert actions.calls == [car.RADIO_LOCK, car.RADIO_LOCK]


def test_no_policy_means_the_pause_is_exactly_as_before(tmp_path):
    async def scenario():
        executor = Executor()
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        orch = CampaignOrchestrator(tmp_path, executor)
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait()

    final = asyncio.run(scenario())
    assert final["state"] == "paused" and final["auto_retries"] == []
    assert "automatic" not in final["human_pause_reason"].lower()


def test_an_operator_pause_request_forbids_the_retry(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)

        def on_run(index):
            if index == 2:
                orch.request_pause_after_pair()

        executor.on_run = on_run
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert actions.calls == []


# ------------------------------------------------------- operator cancels retry
class BlockingSleep:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, seconds):
        self.started.set()
        await self.release.wait()


@pytest.mark.parametrize("action, reason", [("abort", "operator_stop"), ("end", "operator_end")])
def test_operator_stop_or_end_cancels_a_waiting_retry(tmp_path, action, reason):
    async def scenario():
        sleep = BlockingSleep()
        orch, executor, actions, clock = _build(tmp_path, sleep=sleep)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(sleep.started.wait(), 5)
        assert orch.status()["auto_retry_pending"]["retry_number"] == 1
        if action == "abort":
            await orch.abort("operator_abort")
        else:
            await orch.end("operator_end")
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert actions.calls == []
    assert final["state"] == ("paused" if action == "abort" else "ended")
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [("cancelled", reason)]
    assert final["auto_retry_pending"] is None


def test_operator_stop_during_recovery_never_rearms(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        gate = asyncio.Event()
        entered = asyncio.Event()
        rearmed = []

        async def recover(*, cause, campaign, should_continue):
            entered.set()
            await gate.wait()
            if not should_continue():
                return {"resumed": False, "reason": "cancelled", "steps": [{"step": "recover_board", "status": "ok"}]}
            rearmed.append(True)
            await orch.continue_after_arm()
            return {"resumed": True, "steps": []}

        actions.recover = recover
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(entered.wait(), 5)
        stopper = asyncio.ensure_future(orch.abort("operator_abort"))
        await asyncio.sleep(0)
        gate.set()
        await stopper
        return await orch.wait(), rearmed

    final, rearmed = asyncio.run(scenario())
    assert rearmed == []
    assert final["state"] == "paused"
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [("cancelled", "operator_stop")]


def test_the_operators_own_rearm_withdraws_a_waiting_retry(tmp_path):
    async def scenario():
        sleep = BlockingSleep()
        orch, executor, actions, clock = _build(tmp_path, sleep=sleep)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(sleep.started.wait(), 5)
        await orch.continue_after_arm(operator_identity="operator")
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert actions.calls == []
    assert final["state"] == "complete"
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [("cancelled", "operator_rearm")]


# ------------------------------------------------------------------------ D-84
# PM ruling (2026-11-01): the placement confirmation made at the START of a sitting
# covers the automatic retries within that sitting (a retry is not a new sitting: the
# headset is not moved, and each retry re-runs the contact check). "The current
# sitting" = this backend process, this campaign, and no operator Re-arm since the
# confirmation was consumed (an operator Re-arm consumes a fresh one and starts a new
# sitting). A Re-arm by a person at a new sitting still needs a fresh confirmation.
def test_d84_a_retry_within_the_sitting_is_covered_by_the_sittings_confirmation(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, confirmation_count=lambda _cid: 1)
        orch._state["pending_campaign_id"] = "camp-1"
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS]), dict(CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert actions.calls == [car.STREAM_LOSS, car.RADIO_LOCK]
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed", "resumed"]
    # the retries neither required nor consumed a person-recorded confirmation
    assert final["confirmations_used"] == 1
    assert final["resumed_by"] == "campaign_auto_retry"


def test_d84_a_retry_in_a_new_sitting_without_a_spare_confirmation_waits_for_a_person(tmp_path):
    """A new backend process (the code-change case) has no confirmation made in this
    sitting: a paused campaign's retry still needs a person to confirm placement."""

    async def scenario():
        first, executor, _actions, _clock = _build(tmp_path, confirmation_count=lambda _cid: 1)
        first._state["pending_campaign_id"] = "camp-1"
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING])]
        first._auto_retry = None  # the first process pauses without retrying
        await first.start(purpose="hardware_system_test", run_count=4)
        paused = await first.wait()
        assert paused["state"] == "paused"
        # a new process (backend restart) loads the paused campaign from disk
        orch, executor2, actions, clock = _build(tmp_path, confirmation_count=lambda _cid: 1)
        assert orch.status()["state"] == "paused"
        orch._schedule_retry({"cause": car.SD_FILENAME_ACK_MISSING, "run_index": 2,
                              "reason_code": "run_aborted", "original_reason": "x"})
        await orch._retry_task
        return orch.status(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert actions.calls == []  # nothing is touched without the confirmation
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [
        ("needs_human", PLACEMENT_CONFIRMATION_REQUIRED)
    ]
    assert "confirmed by a person" in final["human_pause_reason"]


def test_d84_an_operator_rearm_still_needs_a_fresh_confirmation(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, confirmation_count=lambda _cid: 1)
        orch._auto_retry = None
        orch._state["pending_campaign_id"] = "camp-1"
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await orch.wait()
        refusal = orch.rearm_resume_refusal(dict(orch.status()["frozen_identity"] or {}))
        with pytest.raises(CampaignStateError) as exc:
            await orch.continue_after_arm(operator_identity="person")
        return refusal, exc.value.reason_code

    refusal, code = asyncio.run(scenario())
    assert code == PLACEMENT_CONFIRMATION_REQUIRED


# ------------------------------------------------------- durable record (item E)
def test_every_retry_is_in_the_ledger_and_the_attempts_table(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, plan=["fail"])
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.SD_CLOSE_ACK_MISSING])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait()

    final = asyncio.run(scenario())
    ledger = json.loads((tmp_path / car.LEDGER_FILENAME).read_text())
    assert [e["outcome"] for e in ledger] == ["recovery_failed", "resumed"]
    assert all(e["campaign_id"] == final["campaign_id"] for e in ledger)
    rows = [r for r in campaign_attempt_table.build_rows(tmp_path) if r["outcome"] == "auto-retry"]
    assert len(rows) == 2
    assert all(r["slot"] == 2 and r["rule_code"] == "" for r in rows)
    assert "retry 1 of 12 after sd_close_ack_missing" in rows[0]["reason"]
    assert "waited 60.0 s" in rows[0]["reason"] and "waited 120.0 s" in rows[1]["reason"]
    assert "recover_board=failed" in rows[0]["reason"]
    assert "retry 2 of 12" in rows[1]["reason"] and "outcome: resumed" in rows[1]["reason"]
    assert rows[0]["started_at"].startswith("2027-")
    assert "auto-retry" not in campaign_attempt_table.rule_counts(rows)
    assert "auto-retry" in (tmp_path / campaign_attempt_table.MD_NAME).read_text()


def test_a_backend_restart_never_keeps_a_pending_retry(tmp_path):
    async def first():
        sleep = BlockingSleep()
        orch, executor, actions, clock = _build(tmp_path, sleep=sleep)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(sleep.started.wait(), 5)
        # the process dies here: what is on disk is all that survives
        return (tmp_path / "campaign_state.json").read_text()

    on_disk = asyncio.run(first())
    assert json.loads(on_disk)["auto_retry_pending"]["retry_number"] == 1
    (tmp_path / "campaign_state.json").write_text(on_disk)
    reloaded = CampaignOrchestrator(tmp_path, Executor()).status()
    assert reloaded["state"] == "paused"
    assert reloaded["auto_retry_pending"] is None
    assert "automatic retry" not in reloaded["human_pause_reason"]
    assert reloaded["auto_retries"][-1]["reason"] == "backend_restarted"


# ------------------------------------------ review fix-forward (eeg-review F1/F2/F3/F5)
def _arm_in_flight_actions(orch, actions):
    """A recovery that passes its last should_continue() check, then sits in its Arm
    (as the real POST /api/arm does on a worker thread) until released."""

    entered, release = asyncio.Event(), asyncio.Event()

    async def recover(*, cause, campaign, should_continue):
        assert should_continue()
        entered.set()
        await release.wait()  # the Arm passes here, after the operator's press
        try:
            await orch.continue_after_arm()
        except CampaignStateError as exc:
            return {"resumed": False, "needs_human": True, "reason": exc.reason_code,
                    "steps": [{"step": "rearm", "status": "armed_not_resumed"}]}
        return {"resumed": True, "steps": [{"step": "rearm", "status": "armed_and_resumed"}]}

    actions.recover = recover
    return entered, release


@pytest.mark.parametrize("press", ["abort", "end"])
def test_f1_stop_or_end_during_the_retrys_arm_never_resumes_and_uses_no_confirmation(tmp_path, press):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, confirmation_count=lambda _cid: 10, cancel_wait_s=0.01)
        orch._state["pending_campaign_id"] = "camp-1"
        entered, release = _arm_in_flight_actions(orch, actions)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(entered.wait(), 5)
        used = orch.status()["confirmations_used"]
        # F2: the press returns promptly although the recovery is still in its Arm.
        if press == "abort":
            await asyncio.wait_for(orch.abort("operator_abort"), 2)
        else:
            await asyncio.wait_for(orch.end("operator_end"), 2)
        release.set()
        final = await orch.wait()
        return final, executor, used

    final, executor, used = asyncio.run(scenario())
    assert executor.executed == [1, 2]  # Runs 2 and 3 never ran again
    assert final["state"] == ("paused" if press == "abort" else "ended")
    assert final["confirmations_used"] == used  # D-84: no confirmation spent
    reason = "operator_stop" if press == "abort" else "operator_end"
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [("cancelled", reason)]
    assert final["auto_retry_pending"] is None


def test_a_second_run_that_fails_again_after_each_resume_counts_toward_the_same_budget(tmp_path):
    """The pair interruption rule re-runs the whole pair after each failure of the second Run; the restarted
    first Run completing does not reset the retry streak, so the budget still ends in a pause for a person."""

    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[4] = [dict(CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING if i % 2 == 0 else car.STREAM_LOSS])
            for i in range(13)]  # D-120: the same failure twice in a row would stop the retries
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), executor, clock

    final, executor, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert clock.waits == SCHEDULE
    assert executor.executed == [1, 2] + [3, 4] * 13
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed"] * 12 + ["exhausted"]
    assert final["completed_runs"] == 2 and len(final["pair_restarts"]) == 13


def test_f1_a_cancelled_retry_cannot_resume_even_by_calling_continue_directly(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, cancel_wait_s=0.01)
        entered, release = _arm_in_flight_actions(orch, actions)
        executor.queues[3] = [dict(CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(entered.wait(), 5)
        await orch.cancel_auto_retry("operator_restart")
        release.set()
        return await orch.wait()

    final = asyncio.run(scenario())
    assert final["state"] == "paused" and final["completed_runs"] == 2


def test_f3_operator_activity_withdraws_the_retry_for_the_person(tmp_path):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)

        async def recover(*, cause, campaign, should_continue):
            return {"resumed": False, "operator_active": True, "reason": "a contact check is running",
                    "steps": [{"step": "operator_active", "status": "withdrawn"}]}

        actions.recover = recover
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.SD_FILENAME_ACK_MISSING])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), clock

    final, clock = asyncio.run(scenario())
    assert final["state"] == "paused" and clock.waits == [60.0]  # no further retry
    assert [(e["outcome"], e["reason"]) for e in final["auto_retries"]] == [("cancelled", "operator_activity")]
    assert "automatic retry" not in final["human_pause_reason"]


def test_f5_a_retry_cancelled_by_a_backend_restart_is_in_the_ledger_and_the_log(tmp_path, caplog):
    async def first():
        sleep = BlockingSleep()
        orch, executor, actions, clock = _build(tmp_path, sleep=sleep)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(sleep.started.wait(), 5)
        return (tmp_path / "campaign_state.json").read_text()

    on_disk = asyncio.run(first())
    (tmp_path / "campaign_state.json").write_text(on_disk)
    (tmp_path / car.LEDGER_FILENAME).unlink(missing_ok=True)  # only what the restart writes
    with caplog.at_level("WARNING", logger="eeg.campaign"):
        CampaignOrchestrator(tmp_path, Executor())
    ledger = car.read_ledger(tmp_path)
    assert [(e["outcome"], e["reason"]) for e in ledger] == [("cancelled", "backend_restarted")]
    assert any("backend restarted" in r.getMessage() for r in caplog.records)


def test_f7_pause_text_names_the_arm_budget_and_the_resume_is_marked_automatic(tmp_path):
    async def scenario():
        sleep = BlockingSleep()
        orch, executor, actions, clock = _build(tmp_path, sleep=sleep)
        executor.queues[2] = [dict(CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await orch.start(purpose="hardware_system_test", run_count=4)
        await asyncio.wait_for(sleep.started.wait(), 5)
        text = orch.status()["human_pause_reason"]
        sleep.release.set()
        return text, await orch.wait()

    text, final = asyncio.run(scenario())
    assert "its 3 attempts" in text  # Phase 7 step (a) (old -> successor): "3 Arm attempts"
    assert final["resumed_by"] == "campaign_auto_retry" and final["state"] == "complete"
