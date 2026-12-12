"""One-press campaign (round-33 item 1b): unit tests on the loop with a fake
executor -- run-count validation, resume after a stop, and an OF-08 block
that PAUSES the campaign instead of failing it."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from eeg.campaign import (
    CampaignOrchestrator,
    CampaignStateError,
    CampaignValidationError,
    expected_boundary_scans,
    validate_run_count,
)

pytestmark = pytest.mark.tier1


class FakeExecutor:
    def __init__(self) -> None:
        self.executed: list[int] = []
        self.block = None
        self.pair = "pre_check"
        self.outcomes: dict[int, dict] = {}
        self.resumed = 0
        self.restarted = 0
        self.aborted: list[str] = []
        self.invalidations: list[str] = []

    fail_invalidate = False

    def invalidate_boundary(self, reason):
        if self.fail_invalidate:
            raise RuntimeError("boundary state unreadable")
        self.invalidations.append(reason)

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        return self.outcomes.get(
            run_index, {"status": "completed", "run_id": f"run-{run_index:02d}"}
        )

    def boundary_block(self):
        return self.block

    def last_boundary_verdict(self):
        return {"passed": True, "after_run": len(self.executed)}

    def pair_state(self):
        return self.pair

    async def resume_pair_state(self):
        self.resumed += 1
        self.pair = "run_collection"
        return {"pair_state": "run_collection"}

    async def restart_pair_state(self):
        self.restarted += 1
        self.pair = "pre_check"
        return {}

    async def abort_current(self, reason):
        self.aborted.append(reason)

    # Campaign ownership of the boundary block (2026-10-29): the real executor
    # archives into the boundary store's history; here the fake just records it.
    def archive_boundary_block(self, campaign_id, reason):
        self.archived = getattr(self, "archived", [])
        if self.block is not None:
            self.archived.append({"campaign_id": campaign_id, "reason": reason, "block": self.block})
            self.block = None


# ------------------------------------------------------------- run-count rules
@pytest.mark.parametrize("value", [2, 4, 12, 24])
def test_system_test_accepts_even_two_to_twenty_four(value):
    assert validate_run_count("hardware_system_test", value) == value


@pytest.mark.parametrize("value", [0, 1, -1, 25, 26, 2.5, "4", None, True])
def test_system_test_rejects_everything_else(value):
    with pytest.raises(CampaignValidationError):
        validate_run_count("hardware_system_test", value)


@pytest.mark.parametrize("value", [3, 5, 11, 23])
def test_system_test_refuses_an_odd_count_at_creation_with_a_plain_message(value):
    with pytest.raises(CampaignValidationError) as excinfo:
        validate_run_count("hardware_system_test", value)
    assert excinfo.value.reason_code == "campaign_run_count_odd"
    message = str(excinfo.value)
    assert "even" in message and f"{value} is odd" in message
    assert f"{value - 1}" in message and f"{value + 1}" in message


def test_an_odd_count_is_refused_by_start_and_nothing_is_created(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        with pytest.raises(CampaignValidationError) as excinfo:
            await campaign.start(purpose="hardware_system_test", run_count=3)
        assert excinfo.value.reason_code == "campaign_run_count_odd"
        assert executor.executed == []
        assert campaign.status()["state"] == "idle"

    asyncio.run(scenario())


def test_main_runs_the_planned_count_24_by_default():
    # PM pm162: Main runs the planned count (24 by default); any other count is refused.
    assert validate_run_count("main", None) == 24
    assert validate_run_count("main", 24) == 24
    for bad in (1, 12, 23, 25):
        with pytest.raises(CampaignValidationError) as excinfo:
            validate_run_count("main", bad)
        assert excinfo.value.reason_code == "campaign_main_run_count_not_planned"
    assert validate_run_count("main", None, main_planned=12) == 12
    assert validate_run_count("main", 12, main_planned=12) == 12


def test_other_purposes_have_no_campaign():
    with pytest.raises(CampaignValidationError):
        validate_run_count("rehearsal", 3)


def test_boundary_scan_formula_is_n_plus_one():
    assert expected_boundary_scans(24) == 25
    assert expected_boundary_scans(3) == 4


# --------------------------------------------------------------------- the loop
def test_one_start_runs_all_runs_and_reports_run_n_of_n(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        started = await campaign.start(purpose="hardware_system_test", run_count=4)
        assert started["expected_boundary_scans"] == 5
        final = await campaign.wait()
        return executor, final

    executor, final = asyncio.run(scenario())
    assert executor.executed == [1, 2, 3, 4]
    assert final["state"] == "complete"
    assert final["completed_runs"] == 4
    assert final["run_label"] == "Run 4 of 4"
    assert final["last_boundary_verdict"]["passed"] is True


def test_resume_after_a_stop_continues_from_the_last_completed_run(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        # The pair interruption rule: an interrupted FIRST Run (Run 3) is re-run alone; an interruption after a
        # pair's first Run re-runs the whole pair (tests/test_d117_pair_restart_tv.py).
        executor.outcomes[3] = {
            "status": "aborted", "run_id": "run-03",
            "reason_code": "stream_loss", "reason": "stream lost",
        }
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        paused = await campaign.wait()
        assert paused["state"] == "paused"
        assert paused["completed_runs"] == 2
        assert paused["pause_reason_code"] == "stream_loss"
        # Start must not silently discard a paused campaign.
        with pytest.raises(CampaignStateError):
            await campaign.start(purpose="hardware_system_test", run_count=4)
        # The pair went to Stopped: continuing (after a passed Arm, D-70) goes
        # through the existing pair-state Continue exactly once.
        executor.pair = "stopped"
        executor.outcomes.pop(3)
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, final

    executor, final = asyncio.run(scenario())
    assert executor.resumed == 1
    assert executor.executed == [1, 2, 3, 3, 4]  # Run 3 retried, none repeated
    assert final["state"] == "complete" and final["completed_runs"] == 4


def test_a_restarted_process_finds_the_campaign_paused_not_running(tmp_path: Path):
    async def first():
        executor = FakeExecutor()
        # The pair interruption rule: an interrupted FIRST Run (Run 3) is re-run alone; an interruption after a
        # pair's first Run re-runs the whole pair (tests/test_d117_pair_restart_tv.py).
        executor.outcomes[3] = {"status": "aborted", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await campaign.wait()
        # Simulate the process dying while "running".
        campaign._state["state"] = "running"
        campaign._persist()

    asyncio.run(first())

    async def second():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        status = campaign.status()
        assert status["state"] == "paused"
        assert status["completed_runs"] == 2
        await campaign.continue_after_arm()
        return executor, await campaign.wait()

    executor, final = asyncio.run(second())
    assert executor.executed == [3, 4]
    assert final["state"] == "complete"


def test_of08_block_pauses_the_campaign_it_does_not_fail_it(tmp_path: Path):
    block = {
        "blocked_after_run_id": "run-01", "channels": ["CH03"],
        "rule": "postflight_policy", "next_action": "Re-gel CH03 and re-scan.",
    }

    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        # The block of THIS open campaign (recorded during it) still pauses it.
        executor.block = {**block, "campaign_id": campaign.status()["campaign_id"]}
        paused = await campaign.wait()
        assert executor.executed == [], "no Run may start into a known block"
        assert paused["state"] == "paused"  # not failed
        assert paused["pause_reason_code"] == "boundary_contact_blocked"
        assert "CH03" in paused["human_pause_reason"]
        assert paused["last_boundary_verdict"]["passed"] is False
        # Resume cannot clear the block by itself.
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.continue_after_arm()
        assert excinfo.value.reason_code == "boundary_contact_blocked"
        executor.block = None  # a fresh passing scan resolved it
        await campaign.continue_after_arm()
        return executor, await campaign.wait()

    executor, final = asyncio.run(scenario())
    assert executor.executed == [1, 2, 3, 4]
    assert final["state"] == "complete"


def test_a_block_left_by_the_last_run_pauses_before_complete(tmp_path: Path):
    async def clean():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path / "b", executor)
        original = executor.execute_run

        async def execute_and_block(idx, camp):
            outcome = await original(idx, camp)
            if idx == 2:  # only the LAST Run (of 2) leaves the block behind
                executor.block = {"channels": ["CH01"], "rule": "r", "next_action": "a"}
            return outcome

        executor.execute_run = execute_and_block
        await campaign.start(purpose="hardware_system_test", run_count=2)
        paused = await campaign.wait()
        executor.block = None
        await campaign.continue_after_arm()
        return paused, await campaign.wait(), executor

    paused, final, executor = asyncio.run(clean())
    assert paused["state"] == "paused" and paused["completed_runs"] == 2
    assert final["state"] == "complete"
    assert executor.executed == [1, 2]


def test_restart_needs_ack_and_keeps_superseded_run_ids(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[2] = {"status": "failed", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await campaign.wait()
        executor.pair = "stopped"
        with pytest.raises(CampaignValidationError):
            await campaign.restart(ack_warning=False)
        restarted = await campaign.restart(ack_warning=True)
        assert "retry" in executor.invalidations
        executor.pair = "pre_check"
        executor.outcomes.clear()
        started = await campaign.start(purpose="hardware_system_test", run_count=2)
        assert started["superseded_run_ids"] == ["run-01"], "Start must not wipe superseded ids"
        await campaign.wait()
        return executor, restarted

    executor, restarted = asyncio.run(scenario())
    assert executor.restarted == 1
    assert restarted["state"] == "idle"
    assert restarted["completed_runs"] == 0
    assert restarted["superseded_run_ids"] == ["run-01"]


def test_failed_and_aborted_run_ids_are_recorded_as_superseded(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        # The pair interruption rule: an interrupted FIRST Run (Run 3) is re-run alone; an interruption after a
        # pair's first Run re-runs the whole pair (tests/test_d117_pair_restart_tv.py).
        executor.outcomes[3] = {"status": "failed", "run_id": "run-03-bad", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        return executor, await campaign.wait()

    executor, paused = asyncio.run(scenario())
    assert paused["superseded_run_ids"] == ["run-03-bad"]
    assert "pause" in executor.invalidations or "retry" in executor.invalidations


# ---- N1: a failed invalidation is acted on, never just recorded ----


def test_start_refuses_when_sharing_cannot_be_ended_and_keeps_old_state(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=2)
        await campaign.wait()
        before = campaign.status()
        executor.fail_invalidate = True
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.start(purpose="hardware_system_test", run_count=2)
        assert excinfo.value.reason_code == "boundary_invalidate_failed"
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.restart(ack_warning=True)
        assert excinfo.value.reason_code == "boundary_invalidate_failed"
        return before, campaign.status(), executor

    before, after, executor = asyncio.run(scenario())
    assert after["state"] == before["state"] == "complete"
    assert executor.executed == [1, 2], "no Run may start on a possibly-stale scan"


def test_resume_is_refused_until_a_failed_invalidation_is_retried_successfully(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[2] = {"status": "failed", "reason_code": "x", "reason": "x"}
        original = executor.execute_run

        async def fail_after_start(idx, camp):
            executor.fail_invalidate = True  # the boundary state breaks mid-campaign
            return await original(idx, camp)

        executor.execute_run = fail_after_start
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        paused = await campaign.wait()
        assert paused["boundary_invalidate_error"]  # surfaced in status
        executor.outcomes.pop(2)
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.continue_after_arm()
        assert excinfo.value.reason_code == "boundary_invalidate_failed"
        assert executor.executed == [1, 2]
        executor.fail_invalidate = False
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, final

    executor, final = asyncio.run(scenario())
    assert final["state"] == "complete" and "boundary_invalidate_error" not in final
    # Run 2 (a pair's second Run) did not complete: the whole pair 1-2 is recorded again.
    assert executor.executed == [1, 2, 1, 2, 3, 4]


def _die_running(tmp_path: Path) -> None:
    async def first():
        executor = FakeExecutor()
        executor.outcomes[2] = {"status": "failed", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await campaign.wait()
        campaign._state["state"] = "running"
        campaign._persist()

    asyncio.run(first())


def test_backend_restart_with_failing_invalidation_still_constructs_and_refuses_resume(tmp_path: Path):
    _die_running(tmp_path)
    executor = FakeExecutor()
    executor.fail_invalidate = True
    campaign = CampaignOrchestrator(tmp_path, executor)  # must not raise
    status = campaign.status()
    assert status["state"] == "paused"
    assert status["pause_reason_code"] == "campaign_interrupted"
    assert status["boundary_invalidate_error"]

    async def resume():
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.continue_after_arm()
        assert excinfo.value.reason_code == "boundary_invalidate_failed"

    asyncio.run(resume())


def test_unreadable_saved_state_with_failing_invalidation_still_constructs(tmp_path: Path):
    (tmp_path / "campaign_state.json").write_text("{not json", encoding="utf-8")
    executor = FakeExecutor()
    executor.fail_invalidate = True
    status = CampaignOrchestrator(tmp_path, executor).status()
    assert status["pause_reason_code"] == "campaign_state_unreadable"
    assert status["boundary_invalidate_error"]


# ------------------------------------------- campaign ownership of the block
def test_end_archives_the_unresolved_block_with_the_campaign_id_and_clears_it(tmp_path: Path):
    executor = FakeExecutor()
    campaign = CampaignOrchestrator(tmp_path, executor)

    async def scenario():
        paused = await _pause_on_own_block_async(campaign, executor)
        await campaign.end()
        return paused

    paused = asyncio.run(scenario())
    cid = paused["campaign_id"]
    assert cid
    assert executor.block is None
    assert len(executor.archived) == 1
    assert executor.archived[0]["campaign_id"] == cid
    assert executor.archived[0]["reason"] == "campaign_ended_unresolved"
    assert executor.archived[0]["block"]["channels"] == ["CH03"]


async def _pause_on_own_block_async(campaign, executor):
    await campaign.start(purpose="hardware_system_test", run_count=4)
    executor.block = {
        "blocked_after_run_id": "run-01", "channels": ["CH03"], "rule": "r",
        "next_action": "a", "campaign_id": campaign.status()["campaign_id"],
    }
    return await campaign.wait()


def test_new_campaign_after_ended_one_does_not_pause_on_its_old_block(tmp_path: Path):
    """2026-10-28/29: the old campaign was ENDED; its block must not pause the next."""

    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        old = await _pause_on_own_block_async(campaign, executor)
        # Simulate a block that survived End (e.g. an executor that did not archive).
        survivor = dict(executor.block)
        await campaign.end()
        executor.block = survivor
        await campaign.start(purpose="hardware_system_test", run_count=2)
        final = await campaign.wait()
        return executor, old, final

    executor, old, final = asyncio.run(scenario())
    assert final["state"] == "complete", final.get("human_pause_reason")
    assert executor.executed == [1, 2]
    assert final["campaign_id"] != old["campaign_id"]
    assert executor.archived[-1]["reason"] in ("campaign_ended_unresolved", "stale_block_from_ended_campaign")


def test_start_archives_a_stale_block_of_an_ended_campaign(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        old = await _pause_on_own_block_async(campaign, executor)
        survivor = dict(executor.block)
        await campaign.end()
        executor.archived.clear()
        executor.block = survivor
        await campaign.start(purpose="hardware_system_test", run_count=2)
        await campaign.wait()
        return executor, old

    executor, old = asyncio.run(scenario())
    assert [a["reason"] for a in executor.archived] == ["stale_block_from_ended_campaign"]
    assert executor.archived[0]["block"]["campaign_id"] == old["campaign_id"]


def test_legacy_block_without_campaign_id_is_archived_not_blocking(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.block = {"blocked_after_run_id": "run-09", "channels": ["CH01"], "rule": "r", "next_action": "a"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=2)
        return executor, await campaign.wait()

    executor, final = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert executor.archived[0]["reason"] == "stale_block_from_ended_campaign"
    assert executor.archived[0]["campaign_id"] is None


def test_start_refuses_in_plain_words_while_an_open_campaign_owns_the_block(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await _pause_on_own_block_async(campaign, executor)
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.start(purpose="hardware_system_test", run_count=2)
        return executor, excinfo.value

    executor, err = asyncio.run(scenario())
    assert err.reason_code == "campaign_open_owns_boundary_block"
    assert "End the previous campaign first" in str(err)
    assert executor.block is not None, "the open campaign's block is not touched"


def test_end_resets_a_stopped_pair_state_and_a_stale_one_does_not_pause_the_next(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=2)
        executor.pair = "stopped"  # the pair stops before the loop's first Run
        paused = await campaign.wait()
        assert paused["pause_reason_code"] == "pair_state_stopped"
        await campaign.end()
        assert executor.pair == "pre_check" and executor.restarted == 1
        # A stale 'paused' pair state left behind must not pause the NEW campaign.
        executor.pair = "paused"
        await campaign.start(purpose="hardware_system_test", run_count=2)
        return executor, await campaign.wait()

    executor, final = asyncio.run(scenario())
    assert final["state"] == "complete"
    assert executor.executed == [1, 2]


# ----------------------------------------- review fix-forward (PR #471) F2/F3
MAIN_BLOCK = {"blocked_after_run_id": "main-run-3", "channels": ["CH02"], "rule": "r",
              "next_action": "a", "scientific_purpose": "MAIN_EXPERIMENT"}


def test_main_block_is_not_archived_by_an_hst_start_and_start_refuses(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.block = dict(MAIN_BLOCK)
        campaign = CampaignOrchestrator(tmp_path, executor)
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.start(purpose="hardware_system_test", run_count=2)
        return executor, excinfo.value

    executor, err = asyncio.run(scenario())
    assert err.reason_code == "main_contact_block_active"
    assert "Main contact block is active" in str(err)
    assert executor.block == MAIN_BLOCK and not getattr(executor, "archived", [])


def test_main_pair_state_is_not_reset_by_start_or_end(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await _pause_on_own_block_async(campaign, executor)
        executor.block = None
        await campaign.end()
        executor.pair = "stopped"
        executor.restarted = 0
        executor.block = dict(MAIN_BLOCK)  # Main collection left its gate behind
        with pytest.raises(CampaignStateError):
            await campaign.start(purpose="hardware_system_test", run_count=2)
        return executor

    executor = asyncio.run(scenario())
    assert executor.pair == "stopped" and executor.restarted == 0


def test_end_does_not_archive_a_main_block_or_reset_pair(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await _pause_on_own_block_async(campaign, executor)
        executor.block = dict(MAIN_BLOCK)
        executor.pair = "stopped"
        await campaign.end()
        return executor

    executor = asyncio.run(scenario())
    assert executor.block == MAIN_BLOCK and executor.restarted == 0


def test_start_refuses_when_archiving_a_stale_block_fails(tmp_path: Path):
    async def scenario():
        executor = FakeExecutor()
        executor.block = {"blocked_after_run_id": "run-09", "channels": ["CH01"]}

        def boom(campaign_id, reason):
            raise OSError("disk full")

        executor.archive_boundary_block = boom
        campaign = CampaignOrchestrator(tmp_path, executor)
        with pytest.raises(CampaignStateError) as excinfo:
            await campaign.start(purpose="hardware_system_test", run_count=2)
        return campaign, excinfo.value

    campaign, err = asyncio.run(scenario())
    assert err.reason_code == "boundary_archive_failed"
    assert "disk full" in str(err)
    assert campaign.status()["state"] == "idle"
