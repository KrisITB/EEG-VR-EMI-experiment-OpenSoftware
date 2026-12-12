"""PM issue #2 comment 6579351939 item 3: a non-evaluable pre-flight impedance is a RETRIED
cause for Main and technical validation, with the standard recovery including the board
configuration recovery -- but only when no channel is named as failing a contact limit.

Incident: 2026-11-02 13:55:50Z, Run 21 attempt 2 (technical validation) aborted pre-flight
with the text below; no automatic retry fired. The app's own text says recover and retry:
it is a configuration cause, not a contact result. A measured contact failure stays never
retried and wins over this cause whenever both appear. Fakes only: no hardware, no server.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from eeg import campaign_auto_retry as car
from eeg.protocol_execution import conductor as conductor_module
from eeg.protocols import run_manager as run_manager_module
from tests.test_campaign_auto_recovery import Board, Routes, _actions, _paths, _run
from tests.test_campaign_auto_retry import CAUSE_OUTCOMES, SCHEDULE, _build
from tests.test_main_collection_auto_retry import MAIN_CAUSE_OUTCOMES, _build as _build_main

pytestmark = pytest.mark.tier1

INCIDENT = CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE]["reason"]


# ------------------------------------------------------------ wording source pin
def test_the_classifier_constants_are_the_texts_the_system_writes():
    run_manager = Path(run_manager_module.__file__).read_text(encoding="utf-8")
    conductor = Path(conductor_module.__file__).read_text(encoding="utf-8")
    # run_manager.py writes the two clauses (the first is split over two source lines).
    flat = run_manager.replace('"\n                            "', "")
    assert car._NON_EVALUABLE_TEXT in flat
    assert car._SIXTEEN_CHANNELS_TEXT in run_manager
    # conductor.py joins them behind this prefix into the pre-flight abort.
    assert car._PREFLIGHT_IMPEDANCE_PREFIX in conductor


# --------------------------------------------------------------- classification
def test_the_incident_text_is_the_non_evaluable_cause_for_both_purposes():
    assert car.classify_retry_cause("run_aborted", INCIDENT) == car.IMPEDANCE_NON_EVALUABLE
    main = MAIN_CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE]["abort_reason"]
    assert car.classify_retry_cause(None, main) == car.IMPEDANCE_NON_EVALUABLE
    assert car.IMPEDANCE_NON_EVALUABLE in car.RETRYABLE_CAUSES
    assert car.IMPEDANCE_NON_EVALUABLE in car.BOARD_RECOVERY_CAUSES


def test_sixteen_non_evaluable_channels_repeat_the_clause_and_are_still_the_cause():
    clause = ("Impedance measurement is non-evaluable; preserve evidence and recover the known "
              "channel configuration before retrying")
    text = ("Pre-flight impedance failed the declared input-specific policy: "
            + "; ".join([clause] * 16) + "; Exactly 16 valid phantom channels are required")
    assert car.classify_retry_cause("run_aborted", text) == car.IMPEDANCE_NON_EVALUABLE


@pytest.mark.parametrize("text", [
    # a measured contact failure naming a channel, alongside the non-evaluable text
    INCIDENT + "; impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
    "pre-flight contact check failed: CH07 lead-off; " + INCIDENT,
    # a measured phantom contact failure (value above the limit, railed or saturated): a verdict
    "Pre-flight impedance failed the declared input-specific policy: Impedance measurement is "
    "non-evaluable; preserve evidence and recover the known channel configuration before retrying; "
    "Phantom contact value is invalid, above 750 kOhm, railed, or saturated; "
    "Exactly 16 valid phantom channels are required",
    # any other policy clause is not this cause (fail closed)
    INCIDENT + "; Approved impedance measurement method is absent",
    INCIDENT + "; the board stopped answering during the scan",
    # the "16 valid" clause alone (no non-evaluable measurement) is a contact result
    "Pre-flight impedance failed the declared input-specific policy: Exactly 16 valid phantom "
    "channels are required",
])
def test_a_measured_failure_or_mixed_text_is_never_the_non_evaluable_cause(text):
    assert car.classify_retry_cause("run_aborted", text) is None


# ---------------------------------------------------------------- the recovery
@pytest.mark.parametrize("purpose", ["hardware_system_test", "main"])
def test_the_recovery_runs_the_board_configuration_recovery_then_the_headset_and_arm(purpose):
    board = Board()
    routes = Routes(board)
    actions, state, headset_calls = _actions(board, routes, quest=object())
    result = _run(actions, car.IMPEDANCE_NON_EVALUABLE, campaign={"purpose": purpose})
    assert result["resumed"] is True
    assert board.recovered == 1 and state.modes == []
    assert [s["step"] for s in result["steps"]] == ["recover_board", "prepare_headset", "rearm"]
    assert headset_calls == [True]
    assert _paths(routes) == [("/api/arm", None, purpose)]


# ------------------------------------- technical validation (CampaignOrchestrator)
@pytest.mark.parametrize("purpose, run_count", [("hardware_system_test", 4), ("main", None)])
def test_non_evaluable_is_recovered_on_retry_one(tmp_path, purpose, run_count):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE])]
        await orch.start(purpose=purpose, run_count=run_count)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert clock.waits == [60.0]
    assert actions.calls == [car.IMPEDANCE_NON_EVALUABLE]
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed"]


@pytest.mark.parametrize("purpose, run_count", [("hardware_system_test", 4), ("main", None)])
def test_persistent_non_evaluable_pauses_for_a_person_after_the_second_identical_failure(tmp_path, purpose, run_count):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path, same_failure_stop=True)
        executor.queues[3] = [dict(CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE]) for _ in range(13)]
        await orch.start(purpose=purpose, run_count=run_count)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    # D-120: the same check failing for the same reason twice in a row stops the retries.
    assert clock.waits == SCHEDULE[:1]
    assert actions.calls == [car.IMPEDANCE_NON_EVALUABLE]
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed", car.SAME_FAILURE_TWICE]
    assert "Impedance measurement is non-evaluable" in final["human_pause_reason"]
    assert final["human_pause_reason"].endswith("It needs you now.")


@pytest.mark.parametrize("reason", [
    INCIDENT + "; impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
    "pre-flight contact check failed: impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
])
def test_technical_validation_never_retries_a_measured_or_mixed_failure(tmp_path, reason):
    async def scenario():
        orch, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [{"status": "aborted", "reason_code": "run_aborted", "reason": reason}]
        await orch.start(purpose="hardware_system_test", run_count=4)
        return await orch.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused"
    assert actions.calls == [] and clock.waits == [] and final["auto_retries"] == []


# --------------------------------------------- Main (MainCollectionController)
def test_main_non_evaluable_is_recovered_on_retry_one(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build_main(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "collection_complete"
    assert clock.waits == [60.0]
    assert actions.calls == [car.IMPEDANCE_NON_EVALUABLE]
    assert set(actions.purposes) == {"main"}


def test_main_persistent_non_evaluable_pauses_for_a_person_after_the_second_identical_failure(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build_main(tmp_path, same_failure_stop=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.IMPEDANCE_NON_EVALUABLE]) for _ in range(13)]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor, clock

    final, executor, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    # D-120: the same check failing for the same reason twice in a row stops the retries.
    assert clock.waits == SCHEDULE[:1]
    assert len(executor.attempts[3]) == 2
    assert [e["outcome"] for e in final["auto_retries"]] == ["resumed", car.SAME_FAILURE_TWICE]
    assert "Impedance measurement is non-evaluable" in final["human_pause_reason"]
    assert final["human_pause_reason"].endswith("It needs you now.")


@pytest.mark.parametrize("reason", [
    INCIDENT + "; impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
    "pre-flight contact check failed: impedance for CH03 is 812.0 kOhm, above the 500.0 kOhm limit",
])
def test_main_never_retries_a_measured_or_mixed_failure(tmp_path, reason):
    async def scenario():
        controller, executor, actions, clock = _build_main(tmp_path)
        executor.queues[3] = [{"status": "aborted", "abort_reason": reason}]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate"
    assert actions.calls == [] and clock.waits == [] and final["auto_retries"] == []
