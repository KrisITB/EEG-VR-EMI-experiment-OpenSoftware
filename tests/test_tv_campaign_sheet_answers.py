"""Operator-sheet answers pinned by tests (technical-validation campaign, item 4).

(2) Stop between two Runs, (3) a failed first Run repeats its own slot, a failed second Run re-runs the pair (D-117), (5) End campaign
after the Arm retry budget is spent. Fake executor / emulator state only; no hardware.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eeg.campaign import CampaignOrchestrator

from test_campaign_orchestrator import FakeExecutor
from test_d70_campaign_controls import IDENTITY, app_with_paused_campaign, confirm_placement_for_resume  # noqa: F401  (fixture)

pytestmark = pytest.mark.tier1

# D-117 (issue #2, comment 6685123647) supersedes the earlier sheet answers for the WITHIN-pair case: an
# interruption after Run 1 of a pair and before the end of Run 2 re-runs the whole pair (Run 1 kept as
# superseded). A stop between pairs, and a failed FIRST Run of a pair, are unchanged.


class _StopLandsAtBoundary(FakeExecutor):
    """Run `hold_run` is in flight; the operator presses Stop; it still finishes on its own."""

    def __init__(self, hold_run: int = 2) -> None:
        super().__init__()
        self.hold_run = hold_run
        self.release = asyncio.Event()

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        if run_index == self.hold_run:
            await self.release.wait()
        return {"status": "completed", "run_id": f"run-{run_index:02d}"}

    async def abort_current(self, reason):
        # The Run is already past its recording (finishing); it completes normally.
        self.aborted.append(reason)
        self.release.set()


def test_stop_at_a_run_boundary_aborts_nothing_and_starts_no_further_run(tmp_path: Path):
    async def scenario():
        executor = _StopLandsAtBoundary()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await asyncio.sleep(0.05)
        paused = await campaign.abort("operator_abort")
        return executor, campaign, paused

    executor, campaign, paused = asyncio.run(scenario())
    assert executor.executed == [1, 2]                   # Run 3 (the next pair) never started
    assert paused["state"] == "paused" and paused["completed_runs"] == 2
    assert paused["pause_reason_code"] == "operator_abort"
    assert paused["superseded_run_ids"] == []            # no Run was thrown away


def test_stop_between_pairs_leaves_no_attempt_and_resume_repeats_nothing(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        # What LiveCampaignExecutor._stopped_before_start returns (eeg/routes_campaign.py).
        executor.outcomes[3] = {
            "status": "aborted", "reason_code": "operator_abort",
            "reason": "The campaign was stopped by the operator before Run 3 started.",
        }
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        paused = await campaign.wait()
        executor.outcomes.pop(3)
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, paused, final

    executor, paused, final = asyncio.run(scenario())
    assert paused["completed_runs"] == 2 and paused["superseded_run_ids"] == []
    assert executor.executed == [1, 2, 3, 3, 4]  # Run 3 was never recorded, so it runs once on resume
    assert final["state"] == "complete"


@pytest.mark.parametrize("failing_slot, expected, superseded", [
    (1, [1, 1, 2, 3, 4], ["run-01"]),                       # failed FIRST Run: only its own slot repeats
    (2, [1, 2, 1, 2, 3, 4], ["run-02", "run-01"]),          # D-117: failed SECOND Run re-runs the whole pair
])
def test_a_failed_run_repeats_its_own_slot_or_the_whole_pair_per_d117(tmp_path: Path, failing_slot, expected, superseded):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[failing_slot] = {
            "status": "aborted", "run_id": f"run-{failing_slot:02d}",
            "reason_code": "stream_loss", "reason": "stream lost",
        }
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        paused = await campaign.wait()
        executor.outcomes.pop(failing_slot)
        await campaign.continue_after_arm()
        return executor, paused, await campaign.wait()

    executor, paused, final = asyncio.run(scenario())
    assert paused["superseded_run_ids"] == superseded
    assert executor.executed == expected
    assert final["completed_runs"] == 4


def test_stop_within_a_pair_re_runs_the_whole_pair_per_d117(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[2] = {
            "status": "aborted", "reason_code": "operator_abort",
            "reason": "The campaign was stopped by the operator before Run 2 started.",
        }
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        paused = await campaign.wait()
        executor.outcomes.pop(2)
        await campaign.continue_after_arm()
        return executor, paused, await campaign.wait()

    executor, paused, final = asyncio.run(scenario())
    assert paused["superseded_run_ids"] == ["run-01"]     # Run 1 kept, marked superseded
    assert executor.executed == [1, 2, 1, 2, 3, 4]
    assert final["state"] == "complete" and final["completed_runs"] == 4


def test_end_campaign_works_after_the_arm_retry_budget_is_spent(app_with_paused_campaign, monkeypatch):  # noqa: F811
    import eeg.routes_arm as ra

    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    monkeypatch.setattr(ra, "signature_refusal_content", lambda *a, **k: None)
    monkeypatch.setattr(ra, "immersive_arm_refusal_text", lambda *a, **k: None)
    monkeypatch.setattr(ra, "verify_headset", lambda *a, **k: None)
    monkeypatch.setattr(ra, "wake_and_verify_headset", lambda *a, **k: None)  # D-1: Resume wakes first
    confirm_placement_for_resume(orch)  # D-84: the resume's own gate is not what is under test
    budget = state.arm_attempt_budget
    budget.reset()
    for _ in range(budget.max_attempts):
        budget.consume()
    assert budget.exhausted
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    # Design-review row 9 (PM ruling, fix/dead-ends-20261115): a Re-arm of a paused
    # campaign refills the 3-press budget, so the press is a full Arm attempt again
    # (here it fails at step 1 on the bare test rig), never the "reset is required"
    # dead end. Plain Arm keeps the cap (tests/test_rearm_dead_ends.py).
    assert resp.status_code == 200
    assert "A reset is required" not in resp.text and "failed on all" not in resp.text
    assert resp.json()["state"] != "armed"
    assert orch.status()["state"] == "paused"            # a failing Re-arm changes nothing
    ended = client.post("/api/campaign/end", json={"reason": "operator_end"})
    assert ended.status_code == 200 and ended.json()["state"] == "ended"
    assert ended.json()["run_ids"] == ["run-01", "run-02"]   # finished Runs are kept
    budget.reset()
