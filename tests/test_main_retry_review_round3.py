"""eeg-review round 3 on the F6 dead-loop lane: M1, M2, M3 and N1.

Controller-level tests on fake executors/recovery (no hardware, no sleeping), with the
disk-full case simulated by a failing persist; plus route tests for the direct
``collection-controller/continue`` route's D-92 runtime refusal.
"""

from __future__ import annotations

import asyncio

import pytest

from eeg import campaign_auto_retry as car
from eeg.acquisition.main_collection import MainCollectionController

from tests.test_main_collection_auto_retry import Actions, Clock, MainExec

pytestmark = pytest.mark.tier1


class Notifier:
    def __init__(self) -> None:
        self.events: list = []

    def notify(self, event) -> None:
        self.events.append(event)


def _controller(tmp_path):
    actions = Actions()
    clock = Clock()
    policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0)
    notifier = Notifier()
    controller = MainCollectionController(tmp_path, MainExec(), auto_retry=policy, notifier=notifier)
    actions.controller = controller
    controller._state.update(
        state="paused_by_gate", mode="full_auto", controller_session_id="c1",
        current_formal_slot=2, human_pause_reason="Paused: the radio lock did not clear.",
    )
    return controller, notifier


def _fail_persist(controller, when=lambda: True):
    original = controller._persist

    def persist():
        if when():
            raise OSError(28, "No space left on device")
        return original()

    controller._persist = persist


def _gave_up_notified(notifier) -> bool:
    return any(e.event == "auto_retry_needs_person" for e in notifier.events)


# --------------------------------------------------------------------- M1
def test_m1_a_retry_whose_save_fails_is_rolled_back_and_given_up_by_name(tmp_path):
    controller, notifier = _controller(tmp_path)
    _fail_persist(controller, when=lambda: controller._state.get("auto_retry_pending") is not None)

    async def scenario():
        controller._schedule_retry({"cause": car.RADIO_LOCK, "run_index": 2, "reason_code": "run_aborted"})
        return controller._retry_active()

    active = asyncio.run(scenario())
    status = controller.status()
    assert active is False
    assert status["state"] == "paused_by_gate"
    assert status["auto_retry_pending"] is None  # no "will try to recover by itself" with no task
    assert int(status.get("auto_retry_streak") or 0) == 0
    entry = status["auto_retries"][-1]
    assert entry["outcome"] == "not_retried"
    assert "could not be saved" in entry["reason"] and "No space left on device" in entry["reason"]
    assert "It needs you now" in status["human_pause_reason"]
    assert "recover by itself" not in status["human_pause_reason"]
    assert car.read_ledger(tmp_path)[-1]["outcome"] == "not_retried"
    assert _gave_up_notified(notifier)


# --------------------------------------------------------------------- M2
def test_m2_finish_retry_with_a_failing_save_still_writes_ledger_event_and_notification(tmp_path):
    controller, notifier = _controller(tmp_path)
    pending = {"retry_id": "r1", "campaign_id": "c1", "retry_number": 1, "max_retries": 6,
               "cause": car.RADIO_LOCK, "run_index": 2, "wait_s": 60.0,
               "original_reason": "Paused: the radio lock did not clear."}
    controller._state["auto_retry_pending"] = dict(pending)
    _fail_persist(controller)
    controller._finish_retry(dict(pending), "needs_human", "the board did not answer", {})
    assert controller._state["auto_retry_pending"] is None
    assert controller._state["auto_retries"][-1]["outcome"] == "needs_human"
    assert "No space left on device" in (controller._persist_error or "")
    assert car.read_ledger(tmp_path)[-1]["outcome"] == "needs_human"
    assert "auto_retry_finished" in controller.events_path.read_text(encoding="utf-8")
    assert _gave_up_notified(notifier)


def test_m2_give_up_with_a_failing_save_still_writes_ledger_event_and_notification(tmp_path):
    controller, notifier = _controller(tmp_path)
    _fail_persist(controller)
    controller._give_up({"cause": car.RADIO_LOCK, "run_index": 2}, "exhausted", "tried 6 times")
    assert controller._state["auto_retries"][-1]["outcome"] == "exhausted"
    assert "It needs you now" in controller._state["human_pause_reason"]
    assert car.read_ledger(tmp_path)[-1]["outcome"] == "exhausted"
    assert "auto_retry_finished" in controller.events_path.read_text(encoding="utf-8")
    assert _gave_up_notified(notifier)


# --------------------------------------------------------------------- N1
@pytest.mark.parametrize("mode, expected", [
    ("single_run", "run_one_slot_to_retry_same_slot"),
    ("full_auto", "continue_full_auto"),
])
def test_n1_loop_death_next_action_depends_on_the_mode(tmp_path, mode, expected):
    controller, _ = _controller(tmp_path)
    controller._state["mode"] = mode
    controller._record_loop_death(RuntimeError("the loop broke"))
    assert controller._state["state"] == "failed_internal"
    assert controller._state["next_action"] == expected


# --------------------------------------------------------------------- M3
FP_A = "a" * 64
FP_B = "b" * 64


@pytest.fixture
def continue_client(monkeypatch):
    from fastapi.testclient import TestClient

    import main
    import eeg.routes_arm as routes_arm
    import eeg.routes_protocols as rp

    controller = main.state.main_collection_controller
    calls: list = []
    started: dict = {"fp": FP_A}
    live: dict = {"fp": FP_A}

    async def fake_continue(**kwargs):
        calls.append(kwargs)
        return {"state": "running"}

    monkeypatch.setattr(rp, "signature_refusal", lambda *a, **k: None)
    monkeypatch.setattr(rp, "headset_gate_reason", lambda *a, **k: None)
    monkeypatch.setattr(controller, "status", lambda **_k: {"state": "paused_by_gate",
                                                            "runtime_fingerprint": started["fp"]})
    monkeypatch.setattr(controller, "continue_full_auto", fake_continue)
    monkeypatch.setattr(routes_arm, "_known_runtime_fingerprint", lambda _state: live["fp"])
    yield TestClient(main.app), started, live, calls


def _post(client):
    return client.post("/api/experiments/experiment1.v1/collection-controller/continue",
                       json={"operator_identity": "op"})


def test_m3_continue_route_refuses_a_main_resume_on_a_changed_runtime(continue_client):
    client, started, live, calls = continue_client
    live["fp"] = FP_B
    resp = _post(client)
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "main_runtime_changed"
    assert "A code change blocks a Main resume" in resp.json()["error"]
    assert calls == []


@pytest.mark.parametrize("which", ["started", "live"])
def test_m3_continue_route_fails_closed_on_an_unknown_runtime(continue_client, which):
    client, started, live, calls = continue_client
    (started if which == "started" else live)["fp"] = None
    resp = _post(client)
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "main_runtime_changed"
    assert calls == []


def test_m3_continue_route_continues_on_the_same_runtime(continue_client):
    client, started, live, calls = continue_client
    resp = _post(client)
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
