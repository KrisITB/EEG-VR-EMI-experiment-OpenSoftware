"""ui-ux review F1/F2 on 2ef48273: the cancel-retry route and controllers say what happened.

F2: while Main is the active campaign the cancel always goes to the Main controller and
returns the Main status shape, even if its state just left the paused set.
F1: the reply carries ``auto_retry_cancel`` so the page never infers "cancelled" from an
empty pending field.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg import campaign_auto_retry as car
from tests.test_main_collection_auto_retry import MAIN_CAUSE_OUTCOMES, _build, _until

pytestmark = pytest.mark.tier1


class _Main:
    def __init__(self, state, outcome):
        self._state = state
        self.outcome = outcome
        self.cancelled: list[str] = []

    def status(self, **_k):
        return {"state": self._state, "auto_retry_pending": None, "human_pause_reason": None}

    async def cancel_auto_retry(self, reason="operator_cancel"):
        self.cancelled.append(reason)
        return self.outcome


def _client(tmp_path, controller):
    from eeg import routes_campaign

    app = FastAPI()
    state = type("S", (), {})()
    state.protocols = type("P", (), {"base_dir": tmp_path})()
    state.attempt_registry = type("R", (), {"data_root": tmp_path})()
    state.main_collection_controller = controller
    routes_campaign.register_campaign_routes(app, state, object(), object())
    return TestClient(app)


def test_f2_main_active_but_not_paused_still_cancels_on_the_main_controller(tmp_path):
    controller = _Main("running", "no_retry_pending")  # the retry just resumed
    resp = _client(tmp_path, controller).post("/api/campaign/auto-retry/cancel")
    assert resp.status_code == 200, resp.text
    assert controller.cancelled == ["operator_cancel"]
    body = resp.json()
    assert body["purpose"] == "main" and "controller" in body  # main_status() shape
    assert body["auto_retry_cancel"] == {"cancelled": False, "reason": "no_retry_pending"}


@pytest.mark.parametrize("outcome,cancelled", [("cancelled", True), ("cancel_requested", True),
                                               ("no_retry_pending", False)])
def test_f1_reply_says_whether_the_retry_was_cancelled(tmp_path, outcome, cancelled):
    controller = _Main("paused_by_gate", outcome)
    body = _client(tmp_path, controller).post("/api/campaign/auto-retry/cancel").json()
    assert body["auto_retry_cancel"] == {"cancelled": cancelled, "reason": outcome}


def test_f1_main_controller_reports_cancelled_then_no_retry_pending(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path, gate=True)
        executor.queues[2] = [dict(MAIN_CAUSE_OUTCOMES[car.RADIO_LOCK])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        await _until(lambda: controller._state.get("auto_retry_pending") is not None and controller._retry_active())
        first = await controller.cancel_auto_retry("operator_cancel")
        second = await controller.cancel_auto_retry("operator_cancel")
        clock.gate.set()
        await controller.wait()
        return first, second

    first, second = asyncio.run(scenario())
    assert first in ("cancelled", "cancel_requested")
    assert second == "no_retry_pending"


def test_f1_technical_validation_controller_reports_no_retry_pending():
    from eeg.campaign import CampaignOrchestrator

    orch = object.__new__(CampaignOrchestrator)
    orch._retry_task = None
    assert asyncio.run(orch.cancel_auto_retry("operator_cancel")) == "no_retry_pending"
