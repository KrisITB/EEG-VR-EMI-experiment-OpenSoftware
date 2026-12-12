"""Main's last Run and a not-valid end-of-Run contact check (no re-check any more).

After Run 24, a not-valid post-Run scan records the pair-repeat block
(``kind="post_scan_not_valid"``; the human researcher's decision, 2026-11-15:
reset the board, the pair is recorded again). The Main collection pauses before
``collection_complete`` on that block, as technical validation pauses before
``complete``, and the collection-end hook never runs over it (follow-up N3).
The real-board deferred-reconciliation path is
``tests/test_end_of_run_main_deferred_last_run.py`` (F4).

Tmp workspaces and synthetic executors only.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from eeg.acquisition.main_collection import MainCollectionController
from eeg.protocol_execution import post_scan_not_valid as pnv
from test_main_collection_controller import SyntheticMainExecutor

pytestmark = pytest.mark.tier1


class _LastRunNotValidExecutor(SyntheticMainExecutor):
    """Run 24 is accepted, then its not-valid end-of-Run check leaves the block."""

    def __init__(self) -> None:
        super().__init__()
        self.block: dict | None = None

    async def execute_slot(self, slot, stop_requested, phase_changed):
        result = await super().execute_slot(slot, stop_requested, phase_changed)
        if slot == 24:
            self.block = {"blocked_after_run_id": "run_024", "kind": pnv.KIND, "channels": [],
                          "rule": "post_scan_not_valid (CONFIG2 read 0xD0)", "next_action": pnv.REASON_TEXT}
        return result

    def boundary_block(self):
        return self.block


def _controller(tmp_path: Path, executor):
    ends: list[str] = []
    controller = MainCollectionController(tmp_path, executor, on_end=lambda: ends.append("end"))
    return controller, ends


def test_main_last_run_not_valid_pauses_on_the_block_before_complete(tmp_path):
    async def scenario():
        executor = _LastRunNotValidExecutor()
        controller, ends = _controller(tmp_path, executor)
        await controller.start(mode="full_auto", operator_identity="investigator")
        paused = await controller.wait()
        return executor, paused, list(ends)

    executor, paused, ends = asyncio.run(scenario())

    assert executor.accepted == list(range(1, 25))
    assert paused["state"] == "paused_by_gate"
    assert paused["pause_reason_code"] == "boundary_contact_blocked"
    assert pnv.REASON_TEXT in paused["human_pause_reason"]
    assert "Runs 23 and 24" in paused["human_pause_reason"]
    assert paused["next_action"] == "resolve_boundary_contact_scan_then_resume"
    assert ends == []  # the collection-end hook did not run over the block


def test_main_last_run_continue_while_the_block_is_still_active_stays_paused(tmp_path):
    async def scenario():
        executor = _LastRunNotValidExecutor()
        controller, ends = _controller(tmp_path, executor)
        await controller.start(mode="full_auto", operator_identity="investigator")
        first = await controller.wait()
        await controller.continue_full_auto(operator_identity="investigator")
        second = await controller.wait()
        return first, second, ends

    first, second, ends = asyncio.run(scenario())

    for paused in (first, second):
        assert paused["state"] == "paused_by_gate"
        assert paused["state"] != "collection_complete"
    assert ends == []


def test_tv_last_run_still_gates_complete_on_the_block():
    """TV's last-Run gate (campaign.py) is the model Main follows."""

    from eeg.campaign import CampaignOrchestrator

    source = inspect.getsource(CampaignOrchestrator)
    assert "if self._blocked():" in source
    assert "_recheck_paused" not in source
