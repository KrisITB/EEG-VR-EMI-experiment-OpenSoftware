"""Operator "Pause after this pair" (technical-validation and Main campaigns).

D-145 (human researcher's ruling, 2026-11-22) replaced "Pause after this Run": the
pair in flight finishes normally; the campaign then pauses at the next PAIR
boundary (pressed during a pair's first Run: after the next Run; during its
second Run: after this Run), before the next pair starts, with its own reason
code (``operator_pause_after_pair``: an operator pause, not a failure), so the
pair rule never sets a recorded Run aside. The pending request is visible in the
status and can be cancelled before the boundary. Resume is the usual Re-arm. The
plain Stop (``abort``) is unchanged. Fake executors only: no hardware, no device
commands. (File name kept from before D-145; see also
tests/test_d145_stop_run_and_pause_after_pair.py.)"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.campaign import PAUSE_AFTER_PAIR_REASON_CODE, CampaignOrchestrator, CampaignStateError

pytestmark = pytest.mark.tier1


def test_reason_code_string():
    assert PAUSE_AFTER_PAIR_REASON_CODE == "operator_pause_after_pair"


class GatedExecutor:
    """Each Run waits on its own gate, so a test can act while a Run is in flight."""

    def __init__(self) -> None:
        self.executed: list[int] = []
        self.gates: dict[int, asyncio.Event] = {}
        self.aborted: list[str] = []
        self.pair = "pre_check"
        self.released = 0
        self.entered: dict[int, asyncio.Event] = {}

    def gate(self, i):
        return self.gates.setdefault(i, asyncio.Event())

    def entry(self, i):
        return self.entered.setdefault(i, asyncio.Event())

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        self.entry(run_index).set()
        await self.gate(run_index).wait()
        if self.aborted:
            return {"status": "aborted", "run_id": f"run-{run_index:02d}",
                    "reason_code": "run_aborted", "reason": self.aborted[-1]}
        return {"status": "completed", "run_id": f"run-{run_index:02d}"}

    def boundary_block(self):
        return None

    def last_boundary_verdict(self):
        return {"passed": True}

    def invalidate_boundary(self, reason):
        pass

    def pair_state(self):
        return self.pair

    async def resume_pair_state(self):
        return {}

    async def restart_pair_state(self):
        return {}

    async def abort_current(self, reason):
        self.aborted.append(reason)
        for gate in self.gates.values():
            gate.set()

    async def release_between_runs(self):
        self.released += 1


def test_pause_mid_run_lets_the_pair_finish_then_pauses_without_starting_the_next(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=4)
        await ex.entry(1).wait()
        pending = c.request_pause_after_pair()
        assert pending["pause_after_pair_requested"] is True
        assert pending["pause_after_pair_after_run"] == 2
        assert pending["state"] == "running"
        assert ex.aborted == []  # nothing aborted
        ex.gate(1).set()
        await ex.entry(2).wait()  # D-145: the pair's second Run still starts
        ex.gate(2).set()
        paused = await c.wait()
        return ex, c, paused

    ex, c, paused = asyncio.run(scenario())
    assert ex.executed == [1, 2]  # Run 3 (the next pair) never started
    assert paused["state"] == "paused"
    # The pause fell at the pair boundary: nothing is recorded again, nothing set aside.
    assert paused["completed_runs"] == 2 and paused["run_ids"] == ["run-01", "run-02"]
    assert paused["pause_reason_code"] == "operator_pause_after_pair"
    assert paused["next_action"] == "resume"
    assert paused["pause_after_pair_requested"] is False
    assert paused["superseded_run_ids"] == [] and paused["pair_restarts"] == []
    assert ex.released == 1  # stream released like any pause


def test_resume_after_a_pause_after_pair_continues_with_the_next_pair(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=4)
        await ex.entry(1).wait()
        c.request_pause_after_pair()
        ex.gate(1).set()
        ex.gate(2).set()
        paused = await c.wait()
        assert paused["state"] == "paused"
        ex.gate(3).set()
        ex.gate(4).set()
        resumed = await c.continue_after_arm()
        assert resumed["state"] == "running"
        assert resumed["pause_reason_code"] is None
        assert resumed["pause_after_pair_requested"] is False
        return ex, await c.wait()

    ex, final = asyncio.run(scenario())
    assert ex.executed == [1, 2, 3, 4]  # D-145: no Run recorded again; the next pair (Runs 3-4) follows
    assert final["state"] == "complete" and final["completed_runs"] == 4


def test_cancel_before_the_boundary_lets_the_campaign_carry_on(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=4)
        await ex.entry(1).wait()
        assert c.request_pause_after_pair()["pause_after_pair_requested"] is True
        cancelled = c.cancel_pause_after_pair()
        assert cancelled["pause_after_pair_requested"] is False
        ex.gate(1).set()
        ex.gate(2).set()
        ex.gate(3).set()
        ex.gate(4).set()
        return ex, await c.wait()

    ex, final = asyncio.run(scenario())
    assert ex.executed == [1, 2, 3, 4]
    assert final["state"] == "complete"


def test_request_is_idempotent_and_cancel_without_request_is_a_noop(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=2)
        await ex.entry(1).wait()
        first = c.request_pause_after_pair()["pause_after_pair_requested_at"]
        again = c.request_pause_after_pair()["pause_after_pair_requested_at"]
        assert first == again
        c.cancel_pause_after_pair()
        assert c.cancel_pause_after_pair()["pause_after_pair_requested"] is False
        ex.gate(1).set(); ex.gate(2).set()
        await c.wait()

    asyncio.run(scenario())


def test_pause_after_the_last_run_just_completes_the_campaign(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=2)
        await ex.entry(1).wait()
        c.request_pause_after_pair()
        ex.gate(1).set()
        ex.gate(2).set()  # the pair's second Run is the last Run of the campaign
        return await c.wait()

    final = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert final["pause_after_pair_requested"] is False


def test_request_refused_when_not_running(tmp_path: Path):
    async def scenario():
        c = CampaignOrchestrator(tmp_path, GatedExecutor())
        with pytest.raises(CampaignStateError) as excinfo:
            c.request_pause_after_pair()
        assert excinfo.value.reason_code == "pause_after_pair_not_running"

    asyncio.run(scenario())


def test_the_pending_request_is_durable_and_a_restart_clears_it(tmp_path: Path):
    async def scenario():
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path, ex)
        await c.start(purpose="hardware_system_test", run_count=2)
        await ex.entry(1).wait()
        c.request_pause_after_pair()
        # A new process finds the interrupted campaign paused ("campaign_interrupted"),
        # never with a stale pending pause.
        reloaded = CampaignOrchestrator(tmp_path, GatedExecutor())
        status = reloaded.status()
        ex.gate(1).set(); ex.gate(2).set()
        await c.wait()
        return status

    status = asyncio.run(scenario())
    assert status["state"] == "paused"
    assert status["pause_reason_code"] == "campaign_interrupted"
    assert status["pause_after_pair_requested"] is False


def test_plain_stop_abort_is_unchanged_and_clears_a_pending_pause(tmp_path: Path):
    """Regression: Stop aborts the Run in flight and pauses with the abort reason
    (never the operator-pause code), with or without a pending pause-after-pair. (The D-145
    "Stop this Run now" is ``stop_run_now`` / POST /api/campaign/stop-run, tested separately.)"""

    async def scenario(with_pending: bool):
        ex = GatedExecutor()
        c = CampaignOrchestrator(tmp_path / ("a" if with_pending else "b"), ex)
        await c.start(purpose="hardware_system_test", run_count=4)
        await ex.entry(1).wait()
        if with_pending:
            c.request_pause_after_pair()
        status = await c.abort("operator_abort")
        return ex, status

    for with_pending in (False, True):
        ex, status = asyncio.run(scenario(with_pending))
        assert ex.aborted == ["operator_abort"]
        assert ex.executed == [1]
        assert status["state"] == "paused"
        assert status["pause_reason_code"] == "run_aborted"
        assert status["pause_reason_code"] != PAUSE_AFTER_PAIR_REASON_CODE
        assert status["completed_runs"] == 0
        assert status["superseded_run_ids"] == ["run-01"]
        assert status["pause_after_pair_requested"] is False


# ----------------------------------------------------------------------- routes
def test_routes_expose_request_cancel_and_status_fields(tmp_path: Path, monkeypatch):
    from eeg import routes_campaign

    ex = GatedExecutor()
    orch = CampaignOrchestrator(tmp_path, ex)
    app = FastAPI()
    state = type("S", (), {})()
    state.protocols = type("P", (), {"base_dir": tmp_path})()
    state.attempt_registry = type("R", (), {"data_root": tmp_path})()
    monkeypatch.setattr(routes_campaign, "CampaignOrchestrator", lambda *a, **k: orch)
    routes_campaign.register_campaign_routes(app, state, object(), object())
    client = TestClient(app)

    refused = client.post("/api/campaign/pause-after-pair")
    assert refused.status_code == 409
    assert refused.json()["reason_code"] == "pause_after_pair_not_running"

    async def scenario():
        await orch.start(purpose="hardware_system_test", run_count=2)
        await ex.entry(1).wait()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(scenario())
    resp = client.post("/api/campaign/pause-after-pair")
    body = resp.json()
    assert body["pause_after_pair_requested"] is True and body["state"] == "running"
    assert client.get("/api/campaign/status?purpose=hardware_system_test").json()["pause_after_pair_requested"] is True
    body = client.post("/api/campaign/pause-after-pair/cancel").json()
    assert body["pause_after_pair_requested"] is False
    ex.gate(1).set(); ex.gate(2).set()
    loop.run_until_complete(orch.wait())
    loop.close()


# ------------------------------------------------------------------ Main controller
def _main_ready(accepted: int) -> dict:
    return {
        "storage_ready": True,
        "live_rail_safety": {"status": "clear"},
        "status": "ready",
        "start_allowed": True,
        "accepted_runs": accepted,
        "current_slot": accepted + 1 if accepted < 24 else None,
    }


def _main_controller(tmp_path: Path, slots_total: int = 24):
    from eeg.acquisition.main_collection import CallbackMainCollectionExecutor, MainCollectionController

    progress = {"accepted": 0}
    gates: dict[int, asyncio.Event] = {}
    entered: dict[int, asyncio.Event] = {}
    started: list[int] = []

    async def authority():
        return _main_ready(progress["accepted"])

    async def execute_slot(slot, stop_requested, phase_changed):
        started.append(slot)
        entered.setdefault(slot, asyncio.Event()).set()
        await gates.setdefault(slot, asyncio.Event()).wait()
        progress["accepted"] = slot
        return {"status": "accepted", "accepted_count": slot, "run_id": f"r{slot}", "attempt_id": f"a{slot}"}

    async def abort(reason):
        return {}

    async def reconcile(state, reason):
        return {"ready": True}

    ctrl = MainCollectionController(
        tmp_path,
        CallbackMainCollectionExecutor(
            authority_status=authority, execute_slot=execute_slot,
            abort_current=abort, reconcile_restart=reconcile,
        ),
    )
    return ctrl, gates, entered, started, progress


def test_main_pause_after_pair_pauses_at_the_pair_boundary_and_continues(tmp_path: Path):
    async def scenario():
        ctrl, gates, entered, started, progress = _main_controller(tmp_path)
        # Pressed during Run 2 (the end of a pair): it pauses after Run 2. D-145: pressed during Run 1 it would
        # also pause only after Run 2 (tests/test_d145_stop_run_and_pause_after_pair.py).
        await ctrl.start(mode="full_auto", operator_identity="op")
        await entered.setdefault(1, asyncio.Event()).wait()
        gates.setdefault(1, asyncio.Event()).set()
        await entered.setdefault(2, asyncio.Event()).wait()
        pending = await ctrl.request_pause_after_pair()
        assert pending["pause_after_pair_requested"] is True
        gates.setdefault(2, asyncio.Event()).set()
        await ctrl.wait()
        paused = ctrl.status()
        assert started == [1, 2]
        assert paused["state"] == "paused_by_operator"
        assert paused["pause_reason_code"] == "operator_pause_after_pair"
        assert paused["pause_after_pair_requested"] is False
        assert paused["accepted_count"] == 2
        # resume = the usual Continue (Arm -> continue_full_auto); then cancel path
        await ctrl.continue_full_auto(operator_identity="op")
        await entered.setdefault(3, asyncio.Event()).wait()
        await ctrl.request_pause_after_pair()
        cancelled = await ctrl.cancel_pause_after_pair()
        assert cancelled["pause_after_pair_requested"] is False
        gates.setdefault(3, asyncio.Event()).set()
        await entered.setdefault(4, asyncio.Event()).wait()  # carried on to Run 4
        await ctrl.request_pause_after_pair()
        gates.setdefault(4, asyncio.Event()).set()
        await ctrl.wait()
        return started, ctrl.status()

    started, final = asyncio.run(scenario())
    assert started == [1, 2, 3, 4]
    assert final["pause_reason_code"] == "operator_pause_after_pair"


def test_main_pause_after_pair_refused_when_not_running(tmp_path: Path):
    async def scenario():
        ctrl, *_ = _main_controller(tmp_path)
        with pytest.raises(RuntimeError):
            await ctrl.request_pause_after_pair()

    asyncio.run(scenario())
