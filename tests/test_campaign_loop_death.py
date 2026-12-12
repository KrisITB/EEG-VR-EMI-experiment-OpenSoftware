"""F6 (PM item, issue #2 comment 6578887615): a campaign loop that dies never dies silently.

Incident 2026-11-02 13:37:58Z: the technical-validation loop task (``CampaignOrchestrator._loop``)
died with ``OSError: [Errno 28] No space left on device`` while persisting a
``pair_state_stopped`` pause; asyncio logged "Task exception was never retrieved", and a
following Arm reported ``campaign_resume.resumed true, state running`` with nothing running.

These tests pin: a loop death is a NAMED pause (``campaign_loop_died``) carrying the
exception text, visible in ``status()`` even while the disk is full and persisted once
space returns; a resume reports "resumed" only with a live loop; the same for the Main
controller; and ``campaign_loop_died`` is never retried automatically. Fake executors,
no hardware, no server, no sleeping.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging

import pytest

from eeg import campaign_auto_retry as car
from eeg.acquisition.main_collection import MAIN_NEVER_RETRIED_PAUSE_CODES, MainCollectionController
from eeg.campaign import CampaignOrchestrator, CampaignStateError, resume_report

from tests.test_campaign_auto_retry import Actions, Clock, Executor
from tests.test_main_collection_auto_retry import Actions as MainActions
from tests.test_main_collection_auto_retry import Clock as MainClock
from tests.test_main_collection_auto_retry import MainExec

pytestmark = pytest.mark.tier1

LOOP_DIED = car.LOOP_DIED_REASON_CODE


def _enospc() -> OSError:
    return OSError(errno.ENOSPC, "No space left on device")


class Disk:
    """Wraps an object's persist (and Main's event append) so the disk can be 'full'."""

    def __init__(self, target, *names: str) -> None:
        self.full = False
        self.failures = 0
        for name in names:
            original = getattr(target, name)
            setattr(target, name, self._wrap(original))

    def _wrap(self, original):
        def wrapper(*args, **kwargs):
            if self.full:
                self.failures += 1
                raise _enospc()
            return original(*args, **kwargs)

        return wrapper


class StoppingExecutor(Executor):
    """After Run 1 the pair state reads ``stopped`` and the disk is full (the incident)."""

    def __init__(self, disk_ref: dict) -> None:
        super().__init__()
        self.disk_ref = disk_ref
        self.stop_after_first = True

    def pair_state(self):
        if self.stop_after_first and self.executed:
            self.disk_ref["disk"].full = True
            return "stopped"
        return "run_collection"


def _build(tmp_path, executor=None, *, retry=True):
    executor = executor or Executor()
    actions = Actions()
    clock = Clock()
    policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time) if retry else None
    orch = CampaignOrchestrator(tmp_path, executor, auto_retry=policy)
    actions.orchestrator = orch
    return orch, executor, actions


def _durable(tmp_path) -> dict:
    return json.loads((tmp_path / "campaign_state.json").read_text(encoding="utf-8"))


# --------------------------------------------------------- never retried
def test_loop_died_is_in_the_never_retried_set_for_both_paths():
    assert LOOP_DIED == "campaign_loop_died"
    assert LOOP_DIED in car.NEVER_RETRIED_PAUSE_CODES
    assert LOOP_DIED in MAIN_NEVER_RETRIED_PAUSE_CODES
    # Even when the exception text names a cause the classifier would otherwise retry.
    assert car.classify_retry_cause(LOOP_DIED, "OSError: stream_loss: EEG stream lost") is None


# ------------------------------------------- any unexpected exception, named
def test_an_unexpected_loop_exception_is_a_named_pause_and_the_task_ends_cleanly(tmp_path, caplog):
    async def scenario():
        orch, executor, actions = _build(tmp_path)

        async def broken_body():
            raise ValueError("the loop broke")

        orch._loop_body = broken_body
        with caplog.at_level(logging.ERROR, logger="eeg.campaign"):
            await orch.start(purpose="hardware_system_test", run_count=2)
            task = orch._task
            await orch.wait()
        return orch, task, actions

    orch, task, actions = asyncio.run(scenario())
    assert task.done() and not task.cancelled() and task.exception() is None  # never "never retrieved"
    status = orch.status()
    assert status["state"] == "paused" and status["running"] is False
    assert status["pause_reason_code"] == LOOP_DIED
    assert "ValueError: the loop broke" in status["human_pause_reason"]
    assert status["pause_raw_reason"] == "ValueError: the loop broke"
    assert _durable(tmp_path)["pause_reason_code"] == LOOP_DIED
    assert actions.calls == []  # never retried
    assert any("campaign loop" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


# ------------------------------------------------ the incident: ENOSPC on persist
def test_enospc_while_persisting_a_pause_is_a_named_pause_kept_in_memory_then_saved(tmp_path, caplog):
    ref: dict = {}

    async def scenario():
        orch, executor, actions = _build(tmp_path, StoppingExecutor(ref))
        ref["disk"] = Disk(orch, "_persist")
        with caplog.at_level(logging.ERROR, logger="eeg.campaign"):
            await orch.start(purpose="hardware_system_test", run_count=4)
            task = orch._task
            await orch.wait()
        return orch, task, actions

    orch, task, actions = asyncio.run(scenario())
    disk = ref["disk"]
    assert task.exception() is None
    # Disk still full: the named pause is visible in status() (in memory) and not yet on disk.
    status = orch.status()
    assert status["state"] == "paused" and status["running"] is False
    assert status["pause_reason_code"] == LOOP_DIED
    assert "No space left on device" in status["human_pause_reason"]
    assert "pair_state_stopped" in status["human_pause_reason"]  # what it was doing when it died
    assert "No space left on device" in status["persist_error"]
    assert _durable(tmp_path)["pause_reason_code"] != LOOP_DIED
    assert actions.calls == []  # never retried
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    # Space returns: the next status() saves it.
    disk.full = False
    status = orch.status()
    assert "persist_error" not in status
    durable = _durable(tmp_path)
    assert durable["state"] == "paused" and durable["pause_reason_code"] == LOOP_DIED
    assert "No space left on device" in durable["human_pause_reason"]


# --------------------------------------------- Arm on a dead loop: never "resumed"
def test_resume_on_a_dead_loop_with_the_disk_still_full_is_refused_by_name(tmp_path):
    ref: dict = {}

    async def scenario():
        orch, executor, actions = _build(tmp_path, StoppingExecutor(ref), retry=False)
        ref["disk"] = Disk(orch, "_persist")
        await orch.start(purpose="hardware_system_test", run_count=4)
        await orch.wait()
        executor.stop_after_first = False
        with pytest.raises(CampaignStateError) as caught:
            await orch.continue_after_arm(operator_identity="investigator")
        return orch, caught.value

    orch, error = asyncio.run(scenario())
    assert error.reason_code == "campaign_state_not_saved"
    status = orch.status()
    assert status["state"] == "paused" and status["running"] is False
    assert status["pause_reason_code"] == LOOP_DIED  # unchanged: nothing claims to be running


def test_resume_on_a_dead_loop_once_space_returns_starts_a_fresh_live_loop(tmp_path):
    ref: dict = {}

    async def scenario():
        orch, executor, actions = _build(tmp_path, StoppingExecutor(ref), retry=False)
        ref["disk"] = Disk(orch, "_persist")
        await orch.start(purpose="hardware_system_test", run_count=4)
        await orch.wait()
        executor.stop_after_first = False
        ref["disk"].full = False
        report = await orch.resume_and_report(operator_identity="investigator")
        final = await orch.wait()
        return report, final

    report, final = asyncio.run(scenario())
    assert report["resumed"] is True
    assert final["state"] == "complete" and final["completed_runs"] == 4


def test_a_resume_whose_fresh_loop_dies_at_once_is_not_reported_resumed(tmp_path):
    ref: dict = {}

    async def scenario():
        orch, executor, actions = _build(tmp_path, StoppingExecutor(ref), retry=False)
        ref["disk"] = Disk(orch, "_persist")
        await orch.start(purpose="hardware_system_test", run_count=4)
        await orch.wait()
        executor.stop_after_first = False
        ref["disk"].full = False
        assert "persist_error" not in orch.status()  # space returned: the pending save is flushed
        original = orch._persist

        calls = {"n": 0}

        def fail_after_resume_saved():
            calls["n"] += 1
            if calls["n"] >= 2:  # the resume's own save works; the new loop's first save does not
                raise _enospc()
            return original()

        orch._persist = fail_after_resume_saved
        report = await orch.resume_and_report(operator_identity="investigator")
        await orch.wait()
        return report, orch.status()

    report, status = asyncio.run(scenario())
    assert report["resumed"] is False and report["reason_code"] == LOOP_DIED
    assert report.get("state") != "running"
    assert status["pause_reason_code"] == LOOP_DIED and status["running"] is False


@pytest.mark.parametrize("snapshot, expected", [
    ({"state": "running", "running": True}, {"resumed": True, "state": "running"}),
    ({"state": "complete", "running": False}, {"resumed": True, "state": "complete"}),
    ({"state": "running", "running": False}, {"resumed": False, "reason_code": "campaign_loop_not_running"}),
    ({"state": "paused", "running": False, "pause_reason_code": LOOP_DIED, "human_pause_reason": "x"},
     {"resumed": False, "reason_code": LOOP_DIED}),
])
def test_resume_report_never_says_running_without_a_live_loop(snapshot, expected):
    report = resume_report(snapshot)
    for key, value in expected.items():
        assert report[key] == value
    if not report["resumed"]:
        assert report.get("state") != "running"


# ---------------------------------------------------------------- Main equivalents
def _main(tmp_path):
    executor = MainExec()
    actions = MainActions()
    clock = MainClock()
    policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0)
    controller = MainCollectionController(tmp_path, executor, auto_retry=policy)
    actions.controller = controller
    disk = Disk(controller, "_persist", "_event")
    return controller, executor, actions, disk


def _main_durable(controller) -> dict:
    return json.loads(controller.state_path.read_text(encoding="utf-8"))


def test_main_enospc_while_recording_an_internal_failure_is_a_named_pause_then_saved(tmp_path, caplog):
    async def scenario():
        controller, executor, actions, disk = _main(tmp_path)

        async def on_slot(slot, stop_requested):
            if slot == 2:
                disk.full = True
                raise RuntimeError("slot broke")

        executor.on_slot = on_slot
        with caplog.at_level(logging.ERROR, logger="eeg.acquisition.main_collection"):
            await controller.start(mode="full_auto", operator_identity="investigator")
            task = controller._task
            await controller.wait()
        return controller, executor, actions, disk, task

    controller, executor, actions, disk, task = asyncio.run(scenario())
    assert task.exception() is None
    status = controller.status()
    assert controller.loop_running() is False
    assert status["state"] == "failed_internal"
    assert status["pause_reason_code"] == LOOP_DIED
    assert "No space left on device" in status["human_pause_reason"]
    assert "No space left on device" in status["persist_error"]
    assert actions.calls == []  # never retried
    assert executor.accepted == [1]  # acceptance untouched
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    disk.full = False
    status = controller.status()
    assert "persist_error" not in status
    durable = _main_durable(controller)
    assert durable["state"] == "failed_internal" and durable["pause_reason_code"] == LOOP_DIED


def test_main_resume_with_the_disk_still_full_is_refused_and_nothing_claims_to_run(tmp_path):
    async def scenario():
        controller, executor, actions, disk = _main(tmp_path)

        async def on_slot(slot, stop_requested):
            if slot == 3 and executor.on_slot is not None:  # a first Run (pair interruption rule)
                executor.on_slot = None
                disk.full = True
                raise RuntimeError("slot broke")

        executor.on_slot = on_slot
        await controller.start(mode="full_auto", operator_identity="investigator")
        await controller.wait()
        with pytest.raises(RuntimeError, match="could not be saved"):
            await controller.continue_full_auto(operator_identity="investigator")
        status = controller.status()
        disk.full = False
        await controller.continue_full_auto(operator_identity="investigator")
        live = controller.loop_running()
        final = await controller.wait()
        return status, live, final, executor

    status, live, final, executor = asyncio.run(scenario())
    assert status["state"] == "failed_internal" and status["pause_reason_code"] == LOOP_DIED
    assert live is True  # once space returns the existing resume starts a fresh live loop
    assert final["state"] == "collection_complete" and final["accepted_count"] == 24


def test_main_an_unexpected_loop_exception_is_a_named_pause(tmp_path):
    async def scenario():
        controller, executor, actions, disk = _main(tmp_path)

        async def broken_body():
            raise ValueError("the Main loop broke")

        controller._run_loop_body = broken_body
        await controller.start(mode="full_auto", operator_identity="investigator")
        task = controller._task
        await controller.wait()
        return controller, task, actions

    controller, task, actions = asyncio.run(scenario())
    assert task.exception() is None
    status = controller.status()
    assert controller.loop_running() is False
    assert status["state"] == "failed_internal" and status["pause_reason_code"] == LOOP_DIED
    assert "ValueError: the Main loop broke" in status["human_pause_reason"]
    assert _main_durable(controller)["pause_reason_code"] == LOOP_DIED
    assert actions.calls == []
