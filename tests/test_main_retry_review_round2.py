"""eeg-review round 2 on 5905dcbf (D-90 Main automatic retry): R1-R5 and E.

Controller-level tests on fake executors/recovery (no hardware, no sleeping beyond the
retry's bounded cancel grace), plus two route tests on a bare FastAPI app with a fake
controller. Item D (Main reconnect + between-sittings contact check) was held for the
human researcher and is now decided (D-92): see ``tests/test_d92_main_reconnect_sitting.py``;
the R5 stream-loss test below now asserts the D-92 behaviour.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg import campaign_attempt_table as cat
from eeg import campaign_auto_retry as car
from eeg.acquisition.main_collection import ACTIVE_STATES, PAUSE_AFTER_PAIR_REASON_CODE, MainCollectionController
from eeg.routes_arm import withdraw_main_auto_retry

from tests.test_main_collection_auto_retry import MAIN_CAUSE_OUTCOMES, Actions, Clock, MainExec, _build, _until

pytestmark = pytest.mark.tier1


class Notifier:
    def __init__(self) -> None:
        self.events: list = []

    def notify(self, event) -> None:
        self.events.append(event)


# --------------------------------------------------------------------- R1
def test_r1_main_waiting_text_names_cancel_automatic_retry_never_end_or_stop():
    main = car.retry_pause_text("Paused.", wait_s=60, number=1, max_retries=6, cause=car.RADIO_LOCK, purpose="main")
    assert "Cancel automatic retry" in main
    assert "End campaign" not in main and "press Stop" not in main
    tv = car.retry_pause_text("Paused.", wait_s=60, number=1, max_retries=6, cause=car.RADIO_LOCK)
    assert "press Stop or End campaign to prevent it" in tv  # positive control: TV unchanged


class FakeMainController:
    def __init__(self, pending) -> None:
        self.pending = pending
        self.cancelled: list[str] = []

    def status(self, **_k):
        return {"state": "paused_by_gate", "auto_retry_pending": self.pending,
                "pause_reason_code": "run_aborted", "human_pause_reason": "x"}

    async def cancel_auto_retry(self, reason="operator_cancel"):
        self.cancelled.append(reason)
        self.pending = None
        return "cancelled"


def _campaign_app(tmp_path, controller):
    from eeg import routes_campaign

    app = FastAPI()
    state = type("S", (), {})()
    state.protocols = type("P", (), {"base_dir": tmp_path})()
    state.attempt_registry = type("R", (), {"data_root": tmp_path})()
    state.main_collection_controller = controller
    routes_campaign.register_campaign_routes(app, state, object(), object())
    return TestClient(app)


def test_r1_status_exposes_the_pending_retry_and_the_cancel_route_withdraws_it(tmp_path):
    pending = {"retry_id": "r1", "retry_number": 1, "cause": car.RADIO_LOCK, "wait_s": 60.0}
    controller = FakeMainController(pending)
    client = _campaign_app(tmp_path, controller)
    body = client.get("/api/campaign/status?purpose=main").json()
    assert body["auto_retry_pending"]["retry_id"] == "r1" and body["auto_retry_cancel_available"] is True
    resp = client.post("/api/campaign/auto-retry/cancel")
    assert resp.status_code == 200, resp.text
    assert controller.cancelled == ["operator_cancel"]
    assert resp.json()["auto_retry_pending"] is None and resp.json()["auto_retry_cancel_available"] is False


# --------------------------------------------------------------------- R2
def _waiting_retry_scenario(tmp_path, action):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller._state.get("auto_retry_pending") is not None and controller._retry_active())
        state = type("S", (), {"main_collection_controller": controller})()
        withdrawn = await action(state)
        clock.gate.set()
        await controller.wait()
        return withdrawn, controller.status(), actions

    return asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["operator_arm", "operator_arm_restart"])
def test_r2_an_operator_arm_or_restart_cancels_a_waiting_main_retry(tmp_path, reason):
    withdrawn, status, actions = _waiting_retry_scenario(
        tmp_path, lambda st: withdraw_main_auto_retry(st, reason))
    assert withdrawn is True
    assert actions.calls == []  # the retry never recovered, so it never refilled the Arm budget
    assert status["state"] == "paused_by_gate" and status["auto_retry_pending"] is None
    assert status["auto_retries"][-1]["outcome"] == "cancelled"
    assert status["auto_retries"][-1]["reason"] == reason


def test_r2_the_retrys_own_arm_inside_the_retry_does_not_cancel_it(tmp_path):
    async def own(state):
        token = car.IN_AUTO_RETRY.set(True)
        try:
            return await withdraw_main_auto_retry(state, "operator_arm")
        finally:
            car.IN_AUTO_RETRY.reset(token)

    withdrawn, status, actions = _waiting_retry_scenario(tmp_path, own)
    assert withdrawn is False
    assert actions.calls == [car.RADIO_LOCK]  # positive control: the retry still ran
    assert status["state"] == "collection_complete"


def test_r2_the_arm_and_restart_routes_withdraw_the_main_retry(monkeypatch):
    import main

    controller = main.state.main_collection_controller
    calls: list[str] = []

    async def cancel(reason="operator_cancel"):
        calls.append(reason)

    monkeypatch.setattr(controller, "_retry_active", lambda: True)
    monkeypatch.setattr(controller, "cancel_auto_retry", cancel)
    client = TestClient(main.app, raise_server_exceptions=False)
    client.post("/api/arm/restart", json={"ack_warning": True})
    assert calls == ["operator_arm_restart"]
    main.state.arm_manifest_store.clear_for_restart()


# --------------------------------------------------------------------- R3
def test_r3_pause_after_pair_pressed_after_the_retrys_resume_started_is_not_lost(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        resumed, hold, slot_gate = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def recover(*, cause, campaign, should_continue):
            await controller.continue_full_auto(operator_identity="campaign_auto_retry")
            resumed.set()
            await hold.wait()
            return {"resumed": True, "steps": []}

        actions.recover = recover

        async def on_slot(slot, stop_requested):
            if slot == 3 and len(executor.attempts[3]) == 2:
                await slot_gate.wait()

        executor.on_slot = on_slot
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(resumed.is_set)
        window = (controller._retry_active(), controller._state["state"])
        hold.set()
        pressed = await controller.request_pause_after_pair()
        slot_gate.set()
        return window, pressed, await controller.wait(), executor

    (retry_alive, state_then), pressed, final, executor = asyncio.run(scenario())
    assert retry_alive is True and state_then in ACTIVE_STATES  # the window the review names
    assert pressed["pause_after_pair_requested"] is True
    assert final["state"] == "paused_by_operator" and final["pause_reason_code"] == PAUSE_AFTER_PAIR_REASON_CODE
    # D-145: pressed during Run 3 (a pair's first Run), the pause lands after Run 4, the pair's end.
    assert executor.accepted == [1, 2, 3, 4]


def test_r3_pressed_while_still_paused_it_withdraws_the_retry_and_stays_the_operators(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller._retry_active() and controller._state.get("auto_retry_pending"))
        pressed = await controller.request_pause_after_pair()
        clock.gate.set()
        return pressed, await controller.wait(), actions

    pressed, final, actions = asyncio.run(scenario())
    assert pressed["state"] == "paused_by_gate"  # positive control: unchanged behaviour while paused
    assert actions.calls == [] and final["auto_retries"][-1]["outcome"] == "cancelled"


# --------------------------------------------------------------------- R4
@pytest.mark.parametrize("mode, expected", [
    ("single_run", "run_one_slot_to_retry_same_slot"),
    ("full_auto", "continue_full_auto"),
])
def test_r4_a_system_abort_takes_the_mode_dependent_next_action(tmp_path, mode, expected):
    async def scenario():
        controller = MainCollectionController(tmp_path, (executor := MainExec()))
        executor.queues[1] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode=mode, operator_identity="investigator")
        return await controller.wait()

    final = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate" and final["pause_reason_code"] == "run_aborted"
    assert final["next_action"] == expected


# --------------------------------------------------------------------- R5
def test_r5_d92_a_main_stream_loss_is_now_scheduled_for_a_retry(tmp_path):
    """D-92 reverses R5's stream-loss exclusion: the recovery reconnects and runs the
    between-sittings contact check for Main, as for technical validation."""

    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions, clock

    final, actions, clock = asyncio.run(scenario())
    assert final["state"] == "collection_complete"
    assert actions.calls == [car.STREAM_LOSS] and clock.waits == [60.0]


@pytest.mark.parametrize("plan, outcome", [
    (["fail"] * 12, "exhausted"),
    ([{"resumed": False, "needs_human": True, "reason": "an Arm budget is exhausted", "steps": []}], "needs_human"),
    # D-120, at the REAL 1800 s limit: two identical failures; and 2 x 1000 s of retries.
    ([], car.SAME_FAILURE_TWICE),
    (["fail"] * 6, car.RETRY_TIME_LIMIT_REACHED),
])
def test_r5_give_up_and_needs_human_are_notified(tmp_path, plan, outcome):
    notifier = Notifier()

    async def scenario():
        executor = MainExec()
        actions = Actions(plan)
        clock = Clock()
        kwargs = {}
        if outcome == "exhausted" or outcome == "needs_human":
            kwargs["retry_time_limit_s"] = float("inf")
            kwargs["same_failure_stop"] = False
        if outcome == car.RETRY_TIME_LIMIT_REACHED:
            kwargs["waits_s"] = (1000.0,) * 6
        policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0, **kwargs)
        assert outcome in ("exhausted", "needs_human") or policy.retry_time_limit_s == 1800.0
        controller = MainCollectionController(tmp_path, executor, auto_retry=policy, notifier=notifier)
        actions.controller = controller
        count = 3 if outcome == car.SAME_FAILURE_TWICE else 1
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK]) for _ in range(count)]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait()

    final = asyncio.run(scenario())
    assert final["auto_retries"][-1]["outcome"] == outcome
    kinds = [repr(e) for e in notifier.events]
    notes = [e for e in notifier.events if "auto_retry_needs_person" in repr(e)]
    assert len(notes) == 1, kinds
    assert outcome in repr(notes[0])


def test_r5_a_successful_retry_sends_no_needs_person_notification(tmp_path):
    notifier = Notifier()

    async def scenario():
        executor = MainExec()
        actions = Actions()
        clock = Clock()
        policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0,
                                     retry_time_limit_s=float("inf"), same_failure_stop=False)
        controller = MainCollectionController(tmp_path, executor, auto_retry=policy, notifier=notifier)
        actions.controller = controller
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait()

    final = asyncio.run(scenario())
    assert final["state"] == "collection_complete"
    assert not [e for e in notifier.events if "auto_retry_needs_person" in repr(e)]


# ---------------------------------------------------------------------- E
def _accounting(root: Path, outcome: dict) -> dict:
    async def scenario():
        executor = MainExec()
        controller = MainCollectionController(root, executor)  # no policy: the operator resumes
        executor.queues[3] = [dict(outcome)]
        await controller.start(mode="full_auto", operator_identity="investigator")
        paused = await controller.wait()
        await controller.continue_full_auto(operator_identity="investigator")
        final = await controller.wait()
        return paused, final, executor

    paused, final, executor = asyncio.run(scenario())
    return {
        "attempts_per_slot": {slot: len(a) for slot, a in executor.attempts.items()},
        "attempt_ids_slot3": [a["attempt_id"] for a in executor.attempts[3]],
        "accepted": list(executor.accepted),
        "paused_slot": paused["current_formal_slot"],
        "paused_accepted": paused["accepted_count"],
        "final_accepted": final["accepted_count"],
        "pair_recollection_count": final.get("pair_recollection_count"),
        "final_state": final["state"],
    }


def test_e_a_system_aborted_run_counts_slot_and_pair_repeat_exactly_as_the_base_abort(tmp_path):
    system = _accounting(tmp_path / "system", MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])  # paused_by_gate/run_aborted
    base = _accounting(tmp_path / "base", {"status": "aborted"})  # the base (operator-abort) branch
    assert system == base
    assert system["attempts_per_slot"][3] == 2 and system["final_state"] == "collection_complete"


def _attempt(root: Path, slot: int, attempt: int, started: str) -> None:
    d = root / "experiment1" / "main" / f"run_{slot:03d}" / f"attempt_{attempt:03d}"
    d.mkdir(parents=True)
    (d / "run_manifest.json").write_text(json.dumps(
        {"operational_metadata": {"disposition": "accepted", "started_at": started}}))


def test_e_the_attempt_started_by_an_automatic_retry_is_marked_automatic(tmp_path):
    _attempt(tmp_path, 2, 1, "2027-01-15T08:00:00+00:00")  # the aborted one, before the retry
    _attempt(tmp_path, 2, 2, "2027-01-15T08:05:00+00:00")  # started by the retry's resume
    _attempt(tmp_path, 3, 1, "2027-01-15T08:40:00+00:00")  # the next slot: not the retry's
    recovery = 1_800_000_200.0  # 2027-01-15T08:03:20Z
    car.append_ledger(tmp_path, {"purpose": "main", "outcome": "resumed", "run_index": 2,
                                 "scheduled_at": recovery - 60, "recovery_started_at": recovery,
                                 "finished_at": recovery + 30, "retry_number": 1, "max_retries": 6,
                                 "cause": car.RADIO_LOCK, "steps": []})
    rows = cat.build_rows(tmp_path)
    by = {(r["slot"], r["attempt"]): r for r in rows if r["outcome"] != cat.AUTO_RETRY_OUTCOME}
    assert by[(2, 2)]["started_by"] == cat.STARTED_BY_AUTOMATIC
    assert by[(2, 1)]["started_by"] == "" and by[(3, 1)]["started_by"] == ""
    assert cat.rule_counts(rows) == cat.rule_counts(
        [{**r, "started_by": ""} for r in rows])  # display only: counts unchanged
    assert cat.COLUMNS.index("started_by") == 18  # T-355 appended "continuation" after it
