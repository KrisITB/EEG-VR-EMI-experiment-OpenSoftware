"""W6 (D-104 (6), D-103 (2)-(5)): a finished or paused technical-validation campaign is reopened at a pair.

Unit tests on the orchestrator with a fake executor. No hardware.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from eeg.campaign import CampaignOrchestrator, CampaignStateError
from tests.test_campaign_orchestrator import FakeExecutor

pytestmark = pytest.mark.tier1
EV = ("sd_rerecord_abc.json", "sha256:" + "a" * 64)


def _run(coro):
    return asyncio.run(coro)


async def _finished(tmp_path, n=4):
    executor = FakeExecutor()
    campaign = CampaignOrchestrator(tmp_path, executor)
    await campaign.start(purpose="hardware_system_test", run_count=n)
    await campaign.wait()
    return executor, campaign


def test_complete_campaign_reopens_at_the_pair_and_reruns_only_that_pair(tmp_path: Path):
    async def scenario():
        executor, campaign = await _finished(tmp_path)
        record = campaign.reopen_pair_for_sd_unusable(3, evidence_ref=EV[0], evidence_digest=EV[1])
        paused = campaign.status()
        executor.executed.clear()
        executor.resumed = 0
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, record, paused, final

    executor, record, paused, final = _run(scenario())
    assert record["pair_start"] == 3 and record["pair_end"] == 4 and record["slots"] == [3, 4]
    assert paused["state"] == "paused" and paused["pause_reason_code"] == "sd_rerecord_pending"
    assert paused["rerecord_slots"] == [3, 4] and paused["completed_runs"] == 4
    assert executor.executed == [3, 4]  # odd then even, nothing else
    assert final["state"] == "complete" and final["rerecord_slots"] == [] and final["completed_runs"] == 4
    # the superseded Run ids are kept, the replaced positions hold the new ones
    assert {"run-03", "run-04"} <= set(final["superseded_run_ids"])
    assert final["pair_rerecords"][0]["evidence_ref"] == EV[0]


def test_same_pair_twice_and_two_pairs_in_one_resume(tmp_path: Path):
    async def scenario():
        executor, campaign = await _finished(tmp_path, 6)
        campaign.reopen_pair_for_sd_unusable(2, evidence_ref=EV[0], evidence_digest=EV[1])  # pair 1-2
        with pytest.raises(CampaignStateError) as excinfo:
            campaign.reopen_pair_for_sd_unusable(1, evidence_ref="b", evidence_digest="sha256:b")
        assert excinfo.value.reason_code == "pair_already_queued"
        campaign.reopen_pair_for_sd_unusable(5, evidence_ref="c", evidence_digest="sha256:c")
        executor.executed.clear()
        await campaign.continue_after_arm()
        final = await campaign.wait()
        # No limit: the pair fails again and is redone again.
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref="d", evidence_digest="sha256:d")
        executor.executed.clear()
        await campaign.continue_after_arm()
        again = await campaign.wait()
        return executor, final, again

    executor, final, again = _run(scenario())
    assert executor.executed == [1, 2]
    assert final["state"] == "complete" and len(final["pair_rerecords"]) == 2
    assert again["state"] == "complete" and len(again["pair_rerecords"]) == 3


def test_more_runs_follow_is_false_for_the_last_queued_slot(tmp_path: Path):
    seen = []

    class Spy(FakeExecutor):
        async def execute_run(self, run_index, campaign):
            seen.append((run_index, list(campaign.get("rerecord_slots") or [])))
            return await super().execute_run(run_index, campaign)

    async def scenario():
        executor = Spy()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await campaign.wait()
        seen.clear()
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        await campaign.continue_after_arm()
        await campaign.wait()

    _run(scenario())
    assert seen == [(1, [1, 2]), (2, [2])]


def test_refused_while_running_ended_or_out_of_range(tmp_path: Path):
    async def scenario():
        executor, campaign = await _finished(tmp_path)
        with pytest.raises(CampaignStateError):
            campaign.reopen_pair_for_sd_unusable(9, evidence_ref=EV[0], evidence_digest=EV[1])
        with pytest.raises(CampaignStateError):
            campaign.reopen_pair_for_sd_unusable(0, evidence_ref=EV[0], evidence_digest=EV[1])
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        await campaign.end()
        with pytest.raises(CampaignStateError) as excinfo:
            campaign.reopen_pair_for_sd_unusable(3, evidence_ref="x", evidence_digest="sha256:x")
        return excinfo.value.reason_code

    assert _run(scenario()) == "campaign_not_reopenable"


def test_paused_mid_campaign_redoes_the_pair_before_continuing(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[5] = {"status": "aborted", "run_id": "run-05", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=6)
        await campaign.wait()  # paused after Run 4 (a whole pair is recorded)
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        assert campaign.status()["pause_reason_code"] == "x"  # the existing pause is not hidden
        executor.outcomes.pop(5)
        executor.executed.clear()
        executor.pair = "stopped"
        await campaign.continue_after_arm()
        return executor, await campaign.wait()

    executor, final = _run(scenario())
    assert executor.executed == [1, 2, 5, 6]
    assert final["state"] == "complete"


def test_reopen_survives_a_restart_and_is_idempotent_for_same_evidence(tmp_path: Path):
    async def scenario():
        executor, campaign = await _finished(tmp_path)
        first = campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        again = campaign.reopen_pair_for_sd_unusable(2, evidence_ref=EV[0], evidence_digest=EV[1])
        reloaded = CampaignOrchestrator(tmp_path, FakeExecutor())
        return first, again, reloaded.status()

    first, again, status = _run(scenario())
    assert first == again
    assert status["rerecord_slots"] == [1, 2] and status["state"] == "paused"
