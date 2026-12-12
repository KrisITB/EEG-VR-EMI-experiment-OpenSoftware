"""D-70 (human researcher, 2026-10-21): a paused campaign continues only through
Arm ("Re-arm and resume") or ends ("End campaign"); completed Runs are kept.

Orchestrator-level tests use a fake executor; route-level tests go through the
real app with the Arm attempt faked (the Arm sequence has its own tests)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eeg import headset_placement as hp
from eeg import page_snapshot
from eeg.campaign import CampaignOrchestrator, CampaignStateError

pytestmark = pytest.mark.tier1

IDENTITY = {
    "purpose": "hardware_system_test",
    "methodology_digest": "sha256:meth",
    "signature_id": "sig-1",
    "runtime_fingerprint": "fp-1",
    "config_fingerprint": "cfg-1",
    # D-72: the hardware the campaign started with.
    "headset_serial": "QUEST-1",
    "board_firmware_version": "v3.1.2",
    "board_has_daisy": True,
}


class FakeExecutor:
    def __init__(self) -> None:
        self.executed: list[int] = []
        self.block = None
        self.pair = "pre_check"
        self.outcomes: dict[int, dict] = {}
        self.resumed = 0
        self.released = 0
        self.invalidations: list[str] = []
        self._stream_held = False

    def invalidate_boundary(self, reason):
        self.invalidations.append(reason)

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        return self.outcomes.get(run_index, {"status": "completed", "run_id": f"run-{run_index:02d}"})

    def boundary_block(self):
        return self.block

    def last_boundary_verdict(self):
        return None

    def pair_state(self):
        return self.pair

    async def resume_pair_state(self):
        self.resumed += 1
        self.pair = "run_collection"
        return {}

    async def restart_pair_state(self):
        return {}

    async def abort_current(self, reason):
        return None

    async def release_between_runs(self):
        self.released += 1
        return None


async def _paused_after_run_two(tmp_path, *, end_hook=None):
    executor = FakeExecutor()
    executor.outcomes[3] = {"status": "aborted", "run_id": "run-03", "reason_code": "x", "reason": "x"}
    campaign = CampaignOrchestrator(tmp_path, executor, on_end=end_hook)
    await campaign.start(purpose="hardware_system_test", run_count=4, frozen_identity=dict(IDENTITY))
    paused = await campaign.wait()
    assert paused["state"] == "paused" and paused["completed_runs"] == 2
    return executor, campaign


# ------------------------------------------------------------------ (a) End
def test_end_a_paused_campaign_keeps_runs_and_is_terminal(tmp_path: Path):
    ends = []

    async def scenario():
        executor, campaign = await _paused_after_run_two(tmp_path, end_hook=lambda: ends.append(1) or {"ok": True})
        before = campaign.status()
        ended = await campaign.end("operator_end")
        return executor, campaign, before, ended

    executor, campaign, before, ended = asyncio.run(scenario())
    assert ended["state"] == "ended"
    assert ended["run_ids"] == before["run_ids"] == ["run-01", "run-02"]
    assert ended["superseded_run_ids"] == ["run-03"]
    assert ended["completed_runs"] == 2
    assert ended["end_reason"] == "operator_end"
    assert ended["next_action"] == "start"
    assert ended["headset_restore"] == {"ok": True}
    assert ends == [1]
    assert executor.released >= 1  # the board stream is released
    assert "retry" in executor.invalidations or "pause" in executor.invalidations


def test_ended_survives_restart_and_next_start_is_a_new_campaign(tmp_path: Path):
    async def scenario():
        executor, campaign = await _paused_after_run_two(tmp_path)
        await campaign.end("operator_end")
        revived = CampaignOrchestrator(tmp_path, FakeExecutor())
        status = revived.status()
        fresh = await revived.start(purpose="hardware_system_test", run_count=2)
        final = await revived.wait()
        return status, fresh, final

    status, fresh, final = asyncio.run(scenario())
    assert status["state"] == "ended" and status["run_ids"] == ["run-01", "run-02"]
    assert fresh["completed_runs"] == 0 and fresh["run_ids"] == []
    assert "run-03" in final["superseded_run_ids"]  # earlier campaign's superseded id is kept
    assert final["state"] == "complete"


def test_end_restores_the_headset_off_the_event_loop(tmp_path: Path):
    """eeg-review of PR #424: the D-66 restore is blocking ADB work; End must run
    it on a worker thread (like every other route's restore), never on the loop
    the board stream poll shares."""
    import threading

    seen: dict = {}

    def hook():
        seen["thread"] = threading.get_ident()
        return {"ok": True}

    async def scenario():
        _executor, campaign = await _paused_after_run_two(tmp_path, end_hook=hook)
        seen["loop_thread"] = threading.get_ident()
        return await campaign.end("operator_end")

    ended = asyncio.run(scenario())
    assert ended["state"] == "ended" and ended["headset_restore"] == {"ok": True}
    assert seen["thread"] != seen["loop_thread"]


def test_end_is_refused_while_running_and_for_nothing_to_end(tmp_path: Path):
    async def scenario():
        campaign = CampaignOrchestrator(tmp_path, FakeExecutor())
        with pytest.raises(CampaignStateError) as idle:
            await campaign.end("x")
        gate = asyncio.Event()
        executor = FakeExecutor()
        original = executor.execute_run

        async def slow(idx, camp):
            await gate.wait()
            return await original(idx, camp)

        executor.execute_run = slow
        running = CampaignOrchestrator(tmp_path / "r", executor)
        await running.start(purpose="hardware_system_test", run_count=2)
        await asyncio.sleep(0)
        with pytest.raises(CampaignStateError) as busy:
            await running.end("x")
        gate.set()
        await running.wait()
        return idle.value, busy.value

    idle, busy = asyncio.run(scenario())
    assert idle.reason_code == "campaign_nothing_to_end"
    assert busy.reason_code == "campaign_running_stop_first"


def test_ended_does_not_block_sandbox_or_quality_limits_press():
    from eeg.routes_campaign import campaign_blocking_purpose

    assert campaign_blocking_purpose({"state": "ended", "purpose": "hardware_system_test"}, None) is None
    assert campaign_blocking_purpose({"state": "paused", "purpose": "hardware_system_test"}, None) == "hardware_system_test"


# --------------------------------------------------- (b) continue only via Arm
def test_old_resume_method_is_gone_and_continue_needs_paused(tmp_path: Path):
    async def scenario():
        executor, campaign = await _paused_after_run_two(tmp_path)
        assert not hasattr(campaign, "resume")
        executor.outcomes.pop(3)
        await campaign.continue_after_arm()
        return executor, await campaign.wait()

    executor, final = asyncio.run(scenario())
    assert executor.executed == [1, 2, 3, 3, 4]  # same campaign, from the last completed Run
    assert final["state"] == "complete" and final["run_ids"][:2] == ["run-01", "run-02"]


def test_rearm_refusal_names_what_changed(tmp_path: Path):
    async def scenario():
        _executor, campaign = await _paused_after_run_two(tmp_path)
        ok = campaign.rearm_resume_refusal(dict(IDENTITY))
        out = {}
        for key, label in (
            ("purpose", "purpose"),
            ("signature_id", "signed protocol"),
            ("runtime_fingerprint", "software"),
            ("config_fingerprint", "study configuration"),
        ):
            out[key] = (campaign.rearm_resume_refusal({**IDENTITY, key: "changed"}), label)
        return ok, out

    ok, out = asyncio.run(scenario())
    assert ok is None
    for key, (reason, label) in out.items():
        assert reason and label in reason and "End this campaign" in reason, (key, reason)


D72_REFUSAL = (
    "The headset/EEG board is not the one this campaign started with. "
    "End this campaign and start a new one."
)


def test_d72_same_hardware_passes_and_each_difference_refuses(tmp_path: Path):
    async def scenario():
        _executor, campaign = await _paused_after_run_two(tmp_path)
        same = campaign.rearm_resume_refusal(dict(IDENTITY))
        diffs = {
            key: campaign.rearm_resume_refusal({**IDENTITY, key: value})
            for key, value in (
                ("headset_serial", "QUEST-2"),
                ("board_firmware_version", "v9.9.9"),
                ("board_has_daisy", False),
            )
        }
        return same, diffs

    same, diffs = asyncio.run(scenario())
    assert same is None
    for key, reason in diffs.items():
        assert reason == D72_REFUSAL, (key, reason)


def test_d72_campaign_started_before_d72_must_be_ended(tmp_path: Path):
    legacy = {k: v for k, v in IDENTITY.items() if k not in ("headset_serial", "board_firmware_version", "board_has_daisy")}

    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        executor.outcomes[1] = {"status": "aborted", "reason_code": "x", "reason": "x"}
        await campaign.start(purpose="hardware_system_test", run_count=2, frozen_identity=legacy)
        await campaign.wait()
        return campaign.rearm_resume_refusal(dict(IDENTITY))

    reason = asyncio.run(scenario())
    assert reason and "started before this version" in reason and "End this campaign" in reason


def test_d72_live_identity_reads_headset_firmware_and_daisy_from_existing_sources(app_with_paused_campaign, monkeypatch):
    from eeg import routes_arm

    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(routes_arm, "_setup_identity", lambda st, bfm: {
        "board_identity": "B", "quest_serial": "QUEST-9", "firmware_version": "v3.1.2",
        "commit_sha": "c", "runtime_fingerprint": "fp",
    })
    live = state.campaign_rearm.live_identity("hardware_system_test")
    assert live["headset_serial"] == "QUEST-9"
    assert live["board_firmware_version"] == "v3.1.2"
    assert isinstance(live["board_has_daisy"], bool)


def test_rearm_refused_when_no_recorded_identity_or_block_or_not_paused(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        idle = campaign.rearm_resume_refusal(dict(IDENTITY))
        executor.outcomes[1] = {"status": "aborted", "reason_code": "x", "reason": "x"}
        await campaign.start(purpose="hardware_system_test", run_count=2)  # no identity recorded
        await campaign.wait()
        no_identity = campaign.rearm_resume_refusal(dict(IDENTITY))
        return idle, no_identity

    idle, no_identity = asyncio.run(scenario())
    assert idle and "not paused" in idle
    assert no_identity and "End this campaign" in no_identity
    assert "started before this version" in no_identity and "cannot be resumed" in no_identity
    assert "End campaign" in no_identity and "start a new campaign" in no_identity  # Phase 7 step (a) (old -> successor): "Arm" in the refusal -> "start a new campaign"

    async def blocked(name, block):
        executor, campaign = await _paused_after_run_two(tmp_path / name)
        executor.block = block
        return campaign.rearm_resume_refusal(dict(IDENTITY))

    # D-158 (Option 1): a contact block no longer refuses the operator's Resume (the one
    # Resume clears it); a not-valid end-of-Run block keeps its "Repeat the pair" refusal.
    contact = asyncio.run(blocked("b", {"channels": ["CH03"], "rule": "r", "next_action": "a"}))
    assert "boundary" not in (contact or "").lower()
    not_valid = asyncio.run(blocked("c", {"channels": ["CH03"], "rule": "r", "next_action": "a",
                                          "kind": "post_scan_not_valid"}))
    assert "boundary" in not_valid.lower()


def test_pair_state_continue_still_runs_on_rearm(tmp_path: Path):
    async def scenario():
        executor, campaign = await _paused_after_run_two(tmp_path)
        executor.pair = "stopped"
        executor.outcomes.pop(3)
        await campaign.continue_after_arm()
        await campaign.wait()
        return executor

    assert asyncio.run(scenario()).resumed == 1


# ------------------------------------------------------ (e) paused persists
def test_paused_comes_back_paused_after_restart(tmp_path: Path):
    async def scenario():
        _executor, campaign = await _paused_after_run_two(tmp_path)
        revived = CampaignOrchestrator(tmp_path, FakeExecutor())
        return revived.status()

    status = asyncio.run(scenario())
    assert status["state"] == "paused" and status["completed_runs"] == 2
    assert status["frozen_identity"] == IDENTITY


# ---------------------------------------------------- routes: end / status / arm
@pytest.fixture()
def app_with_paused_campaign(tmp_path, monkeypatch):
    import main

    client = TestClient(main.app)
    hook = main.state.campaign_rearm
    orch = hook.orchestrator()
    saved = (orch._executor, orch._path, orch._state, orch._task)
    orch._executor = FakeExecutor()
    orch._path = tmp_path / "campaign_state.json"
    state = orch._idle_state()
    state.update(
        state="paused", purpose="hardware_system_test", run_count=4, completed_runs=2,
        run_ids=["run-01", "run-02"], pause_reason_code="run_start_refused",
        human_pause_reason="x", next_action="resume", frozen_identity=dict(IDENTITY),
    )
    state["campaign_id"] = "camp-d70"
    orch._state = state
    orch._task = None
    orch._persist()
    # D-84: confirmations are counted in this test's own directory.
    saved_count = orch._confirmation_count
    orch._confirmation_count = lambda cid: hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, cid)
    yield client, main.state, orch
    orch._confirmation_count = saved_count
    orch._executor, orch._path, orch._state, orch._task = saved
    main.state.arm_manifest_store.clear_for_restart()


def confirm_placement_for_resume(orch) -> dict:
    """D-84: record the signed placement confirmation the next Re-arm and resume needs."""

    record = hp.build_confirmation("Dr Example", orch.confirmation_target())
    hp.save_for_campaign(orch._path.parent, hp.LIVE_CAMPAIGN_CONTEXT, record)
    return record


def test_end_route_ends_a_paused_campaign(app_with_paused_campaign):
    client, state, orch = app_with_paused_campaign
    assert state.campaign_active_purpose() == "hardware_system_test"
    resp = client.post("/api/campaign/end", json={"reason": "operator_end"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "ended" and body["run_ids"] == ["run-01", "run-02"]
    assert state.campaign_active_purpose() is None  # no longer blocks the sandbox / limits press
    assert client.get("/api/campaign/status?purpose=hardware_system_test").json()["state"] == "ended"
    assert client.post("/api/campaign/end", json={}).json()["state"] == "ended"  # idempotent


def test_end_route_409_while_running(app_with_paused_campaign, monkeypatch):
    client, _state, orch = app_with_paused_campaign
    monkeypatch.setattr(orch, "_task", SimpleNamespace(done=lambda: False))
    resp = client.post("/api/campaign/end", json={})
    assert resp.status_code == 409 and "Stop" in resp.json()["error"]


def test_end_route_for_a_paused_main_needs_an_explicit_confirm(monkeypatch):
    # Human researcher, 2026-11-15: End on a paused Main ends it as finished, behind a
    # confirm step (tests/test_main_collection_end.py has the full behaviour).
    import main

    ctrl = main.state.main_collection_controller
    monkeypatch.setattr(ctrl, "status", lambda **_k: {"state": "paused_by_operator"})
    resp = TestClient(main.app).post("/api/campaign/end", json={})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "main_end_confirm_required"


def test_status_reports_rearm_fields_when_paused(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    # D-84: without a signed placement confirmation the resume is not offered, and says why.
    unconfirmed = client.get("/api/campaign/status?purpose=hardware_system_test").json()
    assert unconfirmed["rearm_resume_available"] is False
    assert "Confirm the headset placement" in unconfirmed["rearm_resume_refusal"]
    confirm_placement_for_resume(orch)
    # fix 3: the status is a shared snapshot; the confirmation is written in-process (no
    # press), so the shared answer is dropped before reading again (eeg.page_snapshot).
    page_snapshot.reset_all()
    body = client.get("/api/campaign/status?purpose=hardware_system_test").json()
    assert body["rearm_resume_available"] is True and body["rearm_resume_refusal"] is None
    assert body["completed_runs"] == 2 and body["run_count"] == 4 and body["run_label"] == "Run 3 of 4"
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: {**IDENTITY, "runtime_fingerprint": "new"})
    page_snapshot.reset_all()  # fix 3: in-process change, as above
    body = client.get("/api/campaign/status?purpose=hardware_system_test").json()
    assert body["rearm_resume_available"] is False and "software" in body["rearm_resume_refusal"]


def test_old_resume_route_is_gone():
    import main

    assert TestClient(main.app).post("/api/campaign/resume", json={"ack_warning": True}).status_code in (404, 405)


def _fake_attempt(monkeypatch, state, *, arm: bool):
    import eeg.routes_arm as ra

    calls = []

    def attempt(st, bfm, payload=None, **_k):
        calls.append(payload)
        if arm:
            assert st.arm_manifest_store.current() is None  # the full Arm path runs from a clean slate
            st.arm_manifest_store._manifest = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
            return 200, {"state": "armed"}
        return 409, {"error": "Readiness checks failed"}

    monkeypatch.setattr(ra, "attempt_arm", attempt)
    return calls


def test_passing_arm_continues_the_paused_campaign(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    calls = _fake_attempt(monkeypatch, state, arm=True)
    resumed = []
    confirm_placement_for_resume(orch)

    async def fake_continue(identity=None):
        resumed.append(identity)
        return {"resumed": True}

    monkeypatch.setattr(state.campaign_rearm, "continue_after_arm", fake_continue)
    old = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
    state.arm_manifest_store._manifest = old
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1 and len(resumed) == 1
    assert resp.json()["campaign_resume"] == {"resumed": True}


def test_failing_arm_leaves_campaign_paused_and_restores_prior_manifest(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _fake_attempt(monkeypatch, state, arm=False)
    old = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
    state.arm_manifest_store._manifest = old
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert orch.status()["state"] == "paused"
    assert state.arm_manifest_store.current() is old


def test_arm_that_raises_still_restores_prior_manifest(app_with_paused_campaign, monkeypatch):
    """eeg-review of PR #424: an Arm attempt that raises (not returns) must still
    put the prior frozen session back -- the clear happens before the attempt."""
    import eeg.routes_arm as ra

    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))

    def boom(st, bfm, payload=None, **_k):
        raise RuntimeError("serial port vanished mid-Arm")

    monkeypatch.setattr(ra, "attempt_arm", boom)
    confirm_placement_for_resume(orch)
    old = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
    state.arm_manifest_store._manifest = old
    resp = TestClient(client.app, raise_server_exceptions=False).post(
        "/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 500
    assert orch.status()["state"] == "paused"
    assert state.arm_manifest_store.current() is old


def test_rearm_that_would_change_identity_is_refused_without_an_arm_attempt(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: {**IDENTITY, "signature_id": "sig-2"})
    calls = _fake_attempt(monkeypatch, state, arm=True)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert "signed protocol" in resp.json()["error"] and "End this campaign" in resp.json()["error"]
    assert calls == [], "no Arm attempt (and no budget) is spent on a refused re-arm"
    assert orch.status()["state"] == "paused"


def test_rearm_with_a_different_purpose_is_refused(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    calls = _fake_attempt(monkeypatch, state, arm=True)
    resp = client.post("/api/arm", json={"purpose": "rehearsal"})
    assert resp.status_code == 409 and "purpose" in resp.json()["error"]
    assert calls == []


# ------------------------------------------------ (f) pair-recovery text/route
def test_pair_recovery_ends_in_rearm_and_resume():
    from eeg import pair_recovery

    then = pair_recovery.recovery_action(purpose="hardware_system_test")["then"]
    assert then["id"] == "rearm_and_resume" and then["label"].startswith("Resume (")  # Phase 7 step (a) (old -> successor): "Re-arm and resume"
    assert then["route"] == "/api/arm" and then["payload"] == {"purpose": "hardware_system_test"}
    # The machine-readable code is unchanged on purpose (the page keys on it).
    assert pair_recovery.NEXT_ACTION_AFTER_RECOVERY == "resume_to_recollect_both_runs"
