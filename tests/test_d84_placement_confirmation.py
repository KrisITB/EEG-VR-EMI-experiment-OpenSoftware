"""D-84: the signed headset-placement confirmation (backend).

A fixed statement, confirmed by name, bound to a campaign id, append-only. It gates
every technical-test Start and every Re-arm and resume (one confirmation per start or
resume), is refused for Main / non-technical contexts, and is required by the analysis
gate (that half is in ``test_d84_pipeline_test_mode.py`` and ``test_d84_tv_dataset_chain.py``).
All state lives in pytest's throwaway directories."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg import headset_placement as hp
from eeg.analysis.technical_validation_pipeline import PLACEMENT_CONFIRMATION_STATEMENT
from eeg.campaign import PLACEMENT_CONFIRMATION_REQUIRED, CampaignOrchestrator, CampaignStateError
from eeg.routes_headset_placement import register_headset_placement_routes

pytestmark = pytest.mark.tier1

EXACT_STATEMENT = "TECHNICAL TEST: I confirm the VR headset is at least 2 m from the phantom and not facing it (D-84)."
IDENTITY = {
    "purpose": "hardware_system_test", "methodology_digest": "sha256:meth", "signature_id": "sig-1",
    "runtime_fingerprint": "fp-1", "config_fingerprint": "cfg-1",
    "headset_serial": "QUEST-1", "board_firmware_version": "v3.1.2", "board_has_daisy": True,
}


class FakeExecutor:
    def __init__(self) -> None:
        self.outcomes: dict[int, dict] = {}
        self.pair = "pre_check"

    def invalidate_boundary(self, reason):
        pass

    async def execute_run(self, run_index, campaign):
        return self.outcomes.get(run_index, {"status": "completed", "run_id": f"run-{run_index:02d}"})

    def boundary_block(self):
        return None

    def last_boundary_verdict(self):
        return None

    def pair_state(self):
        return self.pair

    async def resume_pair_state(self):
        self.pair = "run_collection"
        return {}

    async def restart_pair_state(self):
        return {}

    async def abort_current(self, reason):
        return None

    async def release_between_runs(self):
        return None


def _orchestrator(tmp_path: Path, executor=None) -> CampaignOrchestrator:
    return CampaignOrchestrator(
        tmp_path, executor or FakeExecutor(),
        confirmation_count=lambda cid: hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, cid),
    )


def _confirm(tmp_path: Path, orch: CampaignOrchestrator, name: str = "Dr Example") -> dict:
    record = hp.build_confirmation(name, orch.confirmation_target())
    hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, record)
    return record


# ------------------------------------------------------------- record + store
def test_statement_is_the_one_exact_constant_and_stored_verbatim(tmp_path):
    assert PLACEMENT_CONFIRMATION_STATEMENT == EXACT_STATEMENT
    record = hp.build_confirmation("  Dr Example ", "camp1")
    assert record["statement"] == EXACT_STATEMENT and record["confirmed_by"] == "Dr Example"
    assert record["campaign_id"] == "camp1" and record["confirmation_id"]
    assert datetime.fromisoformat(record["confirmed_at"]).tzinfo is not None  # server UTC time
    path = hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, record)
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["schema_version"] == hp.CONFIRMATION_SCHEMA and body["confirmation"] == record
    assert "distance" not in path.read_text(encoding="utf-8") and "facing_phantom" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["", "   ", None, 5, "x" * 201])
def test_a_name_is_required(name):
    with pytest.raises(hp.HeadsetPlacementInvalid):
        hp.build_confirmation(name, "camp1")


@pytest.mark.parametrize("campaign_id", [None, "", "../x", "a/b", ".."])
def test_a_safe_campaign_id_is_required(campaign_id):
    with pytest.raises(hp.HeadsetPlacementInvalid):
        hp.build_confirmation("Dr Example", campaign_id)


def test_records_are_append_only(tmp_path):
    first = hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, hp.build_confirmation("A", "camp1"))
    before = first.read_text(encoding="utf-8")
    second = hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, hp.build_confirmation("B", "camp1"))
    assert first != second and first.read_text(encoding="utf-8") == before
    assert hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, "camp1") == 2
    assert hp.load_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, "camp1")["confirmed_by"] == "B"


# ----------------------------------------------- start / resume: one per start
def test_start_is_refused_without_a_confirmation_then_allowed_with_one(tmp_path):
    async def scenario():
        orch = _orchestrator(tmp_path)
        with pytest.raises(CampaignStateError) as caught:
            await orch.start(purpose="hardware_system_test", run_count=2, frozen_identity=dict(IDENTITY))
        assert caught.value.reason_code == PLACEMENT_CONFIRMATION_REQUIRED
        assert "Confirm the headset placement" in str(caught.value)
        assert orch.status()["state"] == "idle"  # nothing was created
        record = _confirm(tmp_path, orch)
        started = await orch.start(purpose="hardware_system_test", run_count=2, frozen_identity=dict(IDENTITY))
        final = await orch.wait()
        return record, started, final, orch

    record, started, final, orch = asyncio.run(scenario())
    assert started["campaign_id"] == record["campaign_id"]  # the confirmation is bound to this campaign
    assert final["state"] == "complete" and orch._state["confirmations_used"] == 1


def test_a_confirmation_is_consumed_by_one_start(tmp_path):
    async def scenario():
        orch = _orchestrator(tmp_path)
        _confirm(tmp_path, orch)
        await orch.start(purpose="hardware_system_test", run_count=2)
        await orch.wait()
        # the finished campaign's confirmation does not carry over to the next campaign
        with pytest.raises(CampaignStateError) as caught:
            await orch.start(purpose="hardware_system_test", run_count=2)
        assert caught.value.reason_code == PLACEMENT_CONFIRMATION_REQUIRED
        second = _confirm(tmp_path, orch)
        started = await orch.start(purpose="hardware_system_test", run_count=2)
        return second, started

    second, started = asyncio.run(scenario())
    assert started["campaign_id"] == second["campaign_id"]


def test_a_confirmation_for_another_campaign_does_not_count(tmp_path):
    async def scenario():
        orch = _orchestrator(tmp_path)
        hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, hp.build_confirmation("A", "someone-elses-campaign"))
        with pytest.raises(CampaignStateError):
            await orch.start(purpose="hardware_system_test", run_count=2)

    asyncio.run(scenario())


def test_resume_is_refused_then_allowed_and_each_resume_needs_its_own(tmp_path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[3] = {"status": "aborted", "run_id": "run-03", "reason_code": "x", "reason": "x"}
        orch = _orchestrator(tmp_path, executor)
        _confirm(tmp_path, orch)
        await orch.start(purpose="hardware_system_test", run_count=6, frozen_identity=dict(IDENTITY))
        paused = await orch.wait()
        assert paused["state"] == "paused"
        # the Start's confirmation is spent: Re-arm and resume is refused until a new one
        assert orch.rearm_resume_refusal(dict(IDENTITY)) == (
            "Confirm the headset placement first: enter your name and "
            "confirm it. Each Start and each Resume needs a fresh confirmation."
        )
        with pytest.raises(CampaignStateError) as caught:
            await orch.continue_after_arm()
        assert caught.value.reason_code == PLACEMENT_CONFIRMATION_REQUIRED
        assert orch.status()["state"] == "paused"
        executor.outcomes.clear()
        resume_record = _confirm(tmp_path, orch)  # a paused campaign: bound to its own id
        assert resume_record["campaign_id"] == paused["campaign_id"]
        assert orch.rearm_resume_refusal(dict(IDENTITY)) is None
        await orch.continue_after_arm()
        final = await orch.wait()
        return final, orch

    final, orch = asyncio.run(scenario())
    assert final["state"] == "complete" and orch._state["confirmations_used"] == 2


def test_second_resume_after_a_second_pause_needs_a_fresh_confirmation(tmp_path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[2] = {"status": "aborted", "run_id": "run-02", "reason_code": "x", "reason": "x"}
        orch = _orchestrator(tmp_path, executor)
        _confirm(tmp_path, orch)
        await orch.start(purpose="hardware_system_test", run_count=6, frozen_identity=dict(IDENTITY))
        await orch.wait()
        _confirm(tmp_path, orch)
        await orch.continue_after_arm()  # run 2 aborts again: paused again
        again = await orch.wait()
        assert again["state"] == "paused"
        assert orch.rearm_resume_refusal(dict(IDENTITY)) is not None  # the resume used its confirmation

    asyncio.run(scenario())


def test_a_confirmation_cannot_be_recorded_while_a_campaign_runs(tmp_path):
    async def scenario():
        orch = _orchestrator(tmp_path)
        _confirm(tmp_path, orch)
        orch._launch = lambda: None  # keep the state "running" without a task
        await orch.start(purpose="hardware_system_test", run_count=2)
        with pytest.raises(CampaignStateError) as caught:
            orch.confirmation_target()
        assert caught.value.reason_code == "campaign_running"

    asyncio.run(scenario())


# ------------------------------------------------------------------ the routes
def _app(tmp_path, monkeypatch, purpose="hardware_system_test", with_campaign=True):
    orch = _orchestrator(tmp_path)
    state = SimpleNamespace(
        attempt_registry=SimpleNamespace(data_root=tmp_path),
        campaign_rearm=SimpleNamespace(orchestrator=lambda: orch) if with_campaign else None,
    )
    monkeypatch.setattr("eeg.routes_headset_placement._held_purpose", lambda _state: purpose)
    app = FastAPI()
    register_headset_placement_routes(app, state)
    return TestClient(app), orch


def _entries(tmp_path):
    directory = tmp_path / "experiment1" / "technical_validation" / hp.LIVE_CAMPAIGN_CONTEXT / hp.PLACEMENT_DIRNAME
    return sorted(directory.glob("entry_*.json")) if directory.is_dir() else []


def test_route_happy_path_binds_to_the_pending_campaign_and_is_append_only(tmp_path, monkeypatch):
    client, orch = _app(tmp_path, monkeypatch)
    status = client.get("/api/headset-placement/confirmation").json()
    assert status["applicable"] is True and status["statement"] == EXACT_STATEMENT
    assert status["confirmed_for_next_start"] is False and status["last_confirmation"] is None

    response = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"})
    assert response.status_code == 200, response.text
    body = response.json()
    record = body["confirmation"]
    assert body["recorded"] is True and body["confirmed_for_next_start"] is True
    assert record["statement"] == EXACT_STATEMENT and record["confirmed_by"] == "Dr Example"
    assert record["campaign_id"] == body["campaign_id"] == orch.confirmation_target()
    datetime.fromisoformat(record["confirmed_at"])
    assert [json.loads(p.read_text())["confirmation"] for p in _entries(tmp_path)] == [record]

    again = client.post("/api/headset-placement/confirmation", json={"name": "Second Person"}).json()
    assert again["recorded"] is False and again["confirmation"] == record  # idempotent while one is pending
    assert set(again) == set(body) and again["confirmed_for_next_start"] is True
    assert len(_entries(tmp_path)) == 1


def test_double_click_records_one_entry_and_one_start_consumes_it(tmp_path, monkeypatch):
    client, orch = _app(tmp_path, monkeypatch)
    first = client.post("/api/headset-placement/confirmation", json={"name": "A"}).json()
    second = client.post("/api/headset-placement/confirmation", json={"name": "A"}).json()
    assert first["recorded"] is True and second["recorded"] is False
    assert second["confirmation"]["confirmation_id"] == first["confirmation"]["confirmation_id"]
    assert len(_entries(tmp_path)) == 1

    async def scenario():
        await orch.start(purpose="hardware_system_test", run_count=2)
        await orch.wait()
        with pytest.raises(CampaignStateError) as caught:  # the one entry was consumed; no spare
            await orch.start(purpose="hardware_system_test", run_count=2)
        assert caught.value.reason_code == PLACEMENT_CONFIRMATION_REQUIRED

    asyncio.run(scenario())
    # a POST after the Start (consumed) records a NEW entry, bound to the next campaign
    third = client.post("/api/headset-placement/confirmation", json={"name": "A"}).json()
    assert third["recorded"] is True and len(_entries(tmp_path)) == 2
    assert third["confirmation"]["campaign_id"] != first["confirmation"]["campaign_id"]


def test_pause_resume_post_is_idempotent_then_new_after_the_resume_consumed_it(tmp_path, monkeypatch):
    client, orch = _app(tmp_path, monkeypatch)
    executor = orch._executor
    executor.outcomes[2] = {"status": "aborted", "run_id": "run-02", "reason_code": "x", "reason": "x"}
    client.post("/api/headset-placement/confirmation", json={"name": "A"})

    async def to_pause():
        await orch.start(purpose="hardware_system_test", run_count=4, frozen_identity=dict(IDENTITY))
        return await orch.wait()

    assert asyncio.run(to_pause())["state"] == "paused"
    r1 = client.post("/api/headset-placement/confirmation", json={"name": "A"}).json()
    r2 = client.post("/api/headset-placement/confirmation", json={"name": "A"}).json()
    assert r1["recorded"] is True and r2["recorded"] is False and len(_entries(tmp_path)) == 2
    executor.outcomes.clear()

    async def resume():
        await orch.continue_after_arm()
        return await orch.wait()

    assert asyncio.run(resume())["state"] == "complete"
    assert orch._state["confirmations_used"] == 2  # the two clicks consumed one confirmation, not two


def test_chain_confirm_start_stamped_attempt_and_the_gate_agree_on_the_campaign_id(tmp_path, monkeypatch):
    """Confirm -> Start a 1-Run technical test -> the attempt the Run stamps carries the confirmation's
    campaign id -> the analysis gate finds the confirmation for that id."""

    from eeg.analysis.technical_validation_pipeline import require_d84_confirmation
    from eeg.protocol_start_service import _stamp_campaign_id
    from eeg.research_provenance import ResearchProvenanceStore
    from eeg.acquisition import FrozenAllocationRuntime
    from eeg.contracts.purpose import AcquisitionPurpose

    client, orch = _app(tmp_path, monkeypatch)
    state = SimpleNamespace(protocols=SimpleNamespace(campaign_id=None))
    stamped: dict = {}

    class StampingExecutor(FakeExecutor):
        async def execute_run(self, run_index, campaign):
            state.protocols.campaign_id = campaign.get("campaign_id")  # as the real executor does
            snapshot = _stamp_campaign_id(
                {"purpose": "TECHNICAL_VALIDATION", "operator_id": "op", "context_id": hp.LIVE_CAMPAIGN_CONTEXT}, state
            )
            allocation = FrozenAllocationRuntime().execution_snapshot(1, AcquisitionPurpose.TECHNICAL_VALIDATION)
            store = ResearchProvenanceStore(tmp_path)
            attempt = Path(store.allocate(allocation, snapshot)["run_dir"])
            stamped["snapshot"] = store.load(attempt)["operational_metadata"]["purpose_snapshot"]
            return {"status": "completed", "run_id": "run-01"}

    orch._executor = StampingExecutor()
    posted = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"}).json()

    async def go():
        await orch.start(purpose="hardware_system_test", run_count=2, frozen_identity=dict(IDENTITY))
        return await orch.wait()

    asyncio.run(go())
    campaign_id = posted["confirmation"]["campaign_id"]
    assert stamped["snapshot"]["campaign_id"] == campaign_id
    found = hp.load_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, stamped["snapshot"]["campaign_id"])
    assert found is not None and found["confirmation_id"] == posted["confirmation"]["confirmation_id"]
    assert require_d84_confirmation(found, campaign_id=campaign_id)["recorded"] is True


@pytest.mark.parametrize("extra", [
    {"statement": "other"}, {"confirmed_at": "2020-01-01T00:00:00+00:00"}, {"campaign_id": "x"},
    {"confirmation_id": "x"}, {"distance_m": 2.0}, {"facing_phantom": False}, {"campaign_context": "x"},
])
def test_the_client_cannot_supply_time_ids_statement_or_any_distance(tmp_path, monkeypatch, extra):
    client, _orch = _app(tmp_path, monkeypatch)
    response = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example", **extra})
    assert response.status_code == 422 and _entries(tmp_path) == []


@pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": "   "}, {"name": "x" * 201}])
def test_a_name_is_required_by_the_route(tmp_path, monkeypatch, payload):
    client, _orch = _app(tmp_path, monkeypatch)
    assert client.post("/api/headset-placement/confirmation", json=payload).status_code == 422
    assert _entries(tmp_path) == []


@pytest.mark.parametrize("purpose", ["main", "rehearsal", None])
def test_main_and_non_technical_contexts_are_refused_and_show_not_applicable(tmp_path, monkeypatch, purpose):
    client, _orch = _app(tmp_path, monkeypatch, purpose=purpose)
    response = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"})
    assert response.status_code == 409
    assert response.json()["reason_code"] == "placement_confirmation_not_applicable"
    assert "technical test" in response.json()["error"]
    assert _entries(tmp_path) == []
    status = client.get("/api/headset-placement/confirmation").json()
    assert status["applicable"] is False and status["confirmed_for_next_start"] is None


def test_no_campaign_to_bind_to_is_refused(tmp_path, monkeypatch):
    client, _orch = _app(tmp_path, monkeypatch, with_campaign=False)
    response = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"})
    assert response.status_code == 409 and response.json()["reason_code"] == "campaign_controls_unavailable"
    assert _entries(tmp_path) == []


def test_a_running_campaign_refuses_a_confirmation(tmp_path, monkeypatch):
    client, orch = _app(tmp_path, monkeypatch)

    async def start():
        _confirm(tmp_path, orch)
        orch._launch = lambda: None
        await orch.start(purpose="hardware_system_test", run_count=2)

    asyncio.run(start())
    before = len(_entries(tmp_path))
    response = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"})
    assert response.status_code == 409 and response.json()["reason_code"] == "campaign_running"
    assert len(_entries(tmp_path)) == before


# ------------------------------------------- the real campaign start route
def test_campaign_start_route_requires_a_confirmation_and_main_is_untouched(tmp_path, monkeypatch):
    import main

    orch = main.state.campaign_rearm.orchestrator()
    saved = (orch._executor, orch._path, orch._state, orch._task, orch._confirmation_count)
    orch._executor, orch._path, orch._state, orch._task = FakeExecutor(), tmp_path / "campaign_state.json", orch._idle_state(), None
    orch._confirmation_count = lambda cid: hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, cid)
    monkeypatch.setattr(orch, "_launch", lambda: None)  # state becomes running; no Run executes
    monkeypatch.setattr("eeg.routes_campaign.signature_refusal", lambda *a, **k: None)
    monkeypatch.setattr("eeg.routes_headset_placement._held_purpose", lambda _s: "hardware_system_test")
    monkeypatch.setattr(main.state.attempt_registry, "data_root", tmp_path, raising=False)
    try:
        client = TestClient(main.app)
        refused = client.post("/api/campaign/start", json={"purpose": "hardware_system_test", "run_count": 2})
        assert refused.status_code == 409 and refused.json()["reason_code"] == PLACEMENT_CONFIRMATION_REQUIRED
        assert orch.status()["state"] == "idle"
        ok = client.post("/api/headset-placement/confirmation", json={"name": "Dr Example"})
        assert ok.status_code == 200, ok.text
        started = client.post("/api/campaign/start", json={"purpose": "hardware_system_test", "run_count": 2})
        assert started.status_code == 200, started.text
        assert started.json()["campaign_id"] == ok.json()["confirmation"]["campaign_id"]
        # Main's start never consults the confirmation (no controller: it stops before any Main state is touched)
        monkeypatch.setattr(main.state, "main_collection_controller", None, raising=False)
        orch._confirmation_count = lambda cid: pytest.fail("Main must not consult the placement confirmation")
        main_start = client.post("/api/campaign/start", json={"purpose": "main", "run_count": 24})
        assert main_start.json()["reason_code"] == "collection_controller_unavailable"
    finally:
        orch._executor, orch._path, orch._state, orch._task, orch._confirmation_count = saved
