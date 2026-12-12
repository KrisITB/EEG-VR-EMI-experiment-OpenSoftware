"""The live paused campaign 4fa97f2e, loaded by this PR's code (PR #662 review item 6).

The durable files of the real paused technical-validation campaign (Run 6 of
2026-11-15: the post-Run scan failed CH01/CH02 on the old end-of-Run order) were
copied read-only into ``.scratch/live_state_4fa97f2e_20261115T1137Z/``
(gitignored, so this file SKIPS when the copy is absent). Each test copies them
into its own pytest tmp workspace first; the copies are never modified (checked
against their ``SHA256SUMS.txt``). No device, no live server.

What the PR code does with that exact state:

(a) the stored pair-repeat block is still offered (``own_boundary_scan_failed_repeat_pair``,
    channels CH01/CH02, pair Runs 5-6, action ``fresh_contact_scan_and_repeat_pair``);
(b) Re-arm and resume is still refused with the boundary-block text;
(c) Run 6 shows ``NOT_STARTED`` / "Run 6" in the pair table: the old code recorded
    the aborted Run 6 only in ``superseded_run_ids`` (``run_ids[5]`` is ``None``) and
    never wrote an ``aborted_runs`` entry, so the PR's ABORTED label cannot apply to
    this campaign. That is expected for this old-code state. The missing
    ``aborted_runs`` key does not crash: loading fills it with ``{}``;
(d) after a deploy (a different runtime fingerprint) plus a fresh Sign on it (a new
    signature id made on that fingerprint), the D-87 carry-over applies: before the
    pair repeat the only refusal is still the boundary block (not the software
    change); the pair repeat (supersede, then a passing fresh scan clears the block)
    makes Re-arm and resume allowed, and resuming re-records Run 5 first, on the
    new runtime, with the carry-over recorded in ``runtime_updates``.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from pathlib import Path

import pytest

from eeg import pair_recovery, runtime_carryover
from eeg.campaign import CAMPAIGN_STATE_FILENAME, CampaignOrchestrator
from eeg.protocol_execution import boundary_contact
from eeg.protocol_execution.boundary_contact import BOUNDARY_STATE_FILENAME
from tests.test_d70_campaign_controls import FakeExecutor

SOURCE = Path(__file__).resolve().parents[1] / ".scratch" / "live_state_4fa97f2e_20261115T1137Z"
FILES = (
    CAMPAIGN_STATE_FILENAME,
    "campaign_pair_recoveries.json",
    "campaign_auto_retries.json",
    BOUNDARY_STATE_FILENAME,
)
CAMPAIGN_ID = "4fa97f2e712a482abb87813fcf9e9201"
BLOCK_REFUSAL = "A boundary-contact block is still active"
NEW_RUNTIME = "f" * 64
NEW_SIGNATURE = "protocol_signature_20261115T120000Z_newsign1"

pytestmark = pytest.mark.skipif(
    not (SOURCE / "SHA256SUMS.txt").is_file(),
    reason="live-state copy .scratch/live_state_4fa97f2e_20261115T1137Z is absent (gitignored)",
)


def _sums() -> dict[str, str]:
    expected = {}
    for line in (SOURCE / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            expected[name.lstrip("*").strip()] = digest
    return expected


@pytest.fixture
def workspace(tmp_path):
    expected = _sums()
    for name in FILES:
        shutil.copy2(SOURCE / name, tmp_path / name)
    yield tmp_path
    # The read-only source copy is never modified by anything here.
    for name, digest in expected.items():
        assert hashlib.sha256((SOURCE / name).read_bytes()).hexdigest() == digest, name


class _WorkspaceExecutor(FakeExecutor):
    """The live executor's boundary reads, on the tmp workspace's schedule file."""

    def __init__(self, base_dir: Path) -> None:
        super().__init__()
        self.base_dir = base_dir

    def boundary_block(self):
        return boundary_contact.active_block(self.base_dir)

    def invalidate_boundary(self, reason):
        super().invalidate_boundary(reason)
        boundary_contact.invalidate(self.base_dir, reason=reason)


def _orchestrator(workspace: Path, executor=None, *, confirmations: int = 0):
    executor = executor or _WorkspaceExecutor(workspace)
    # D-84: a stand-in for the placement confirmations recorded for this campaign
    # (0 = none beyond those it already used).
    campaign = CampaignOrchestrator(
        workspace, executor, confirmation_count=lambda cid: confirmations if cid == CAMPAIGN_ID else 0
    )
    return executor, campaign


def _new_software_identity(campaign) -> dict:
    frozen = dict(campaign._state["frozen_identity"])
    assert frozen["runtime_fingerprint"] != NEW_RUNTIME
    return {
        **frozen,
        "runtime_fingerprint": NEW_RUNTIME,
        "signature_id": NEW_SIGNATURE,
        "signed_runtime_fingerprint": NEW_RUNTIME,
    }


def test_a_stored_pair_repeat_is_still_offered_for_ch01_ch02(workspace):
    _e, campaign = _orchestrator(workspace)
    assert campaign._state["campaign_id"] == CAMPAIGN_ID
    assert campaign._state["state"] == "paused"

    offer = campaign.pair_recovery_state()

    assert offer["offered"] is True and offer["phase"] == "recovery_offered", offer
    assert offer["reason_code"] == "own_boundary_scan_failed_repeat_pair"
    assert offer["failed_scan"]["channels"] == ["CH01", "CH02"]
    assert "CH01" in offer["reason"] and "CH02" in offer["reason"] and "Run 6" in offer["reason"]
    assert [m["run_index"] for m in offer["affected_attempts"]] == [5, 6]
    assert offer["action"]["id"] == pair_recovery.ACTION_ID == "fresh_contact_scan_and_repeat_pair"


def test_b_rearm_and_resume_is_still_refused_with_the_boundary_block_text(workspace):
    _e, campaign = _orchestrator(workspace, confirmations=99)
    same = dict(campaign._state["frozen_identity"])

    refusal = campaign.rearm_resume_refusal(same)

    assert refusal is not None and refusal.startswith(BLOCK_REFUSAL), refusal


def test_c_run_6_shows_not_started_for_this_old_code_state(workspace):
    _e, campaign = _orchestrator(workspace)
    # The old code wrote no aborted_runs entry; loading supplies an empty one.
    assert campaign._state.get("aborted_runs") == {}
    assert campaign._state["run_ids"][5] is None
    assert campaign._own_superseded()[-1] == "run_006"

    members = {m["run_index"]: m for m in campaign.pair_recovery_state()["affected_attempts"]}

    assert members[5]["status"] == "COMPLETED" and members[5]["run_id"] == "run_005"
    assert members[6]["status"] == "NOT_STARTED", members[6]
    assert members[6]["label"] == "Run 6"
    assert members[6]["run_id"] is None
    assert members[6]["failed_boundary_scan"] is True


def test_d_after_a_deploy_and_a_fresh_sign_the_pair_repeat_path_is_reachable(workspace):
    used = int(_orchestrator(workspace)[1]._state.get("confirmations_used") or 0)
    executor, campaign = _orchestrator(workspace, confirmations=used + 1)
    live = _new_software_identity(campaign)
    before_runtimes = campaign.carryover_runtimes()
    assert campaign._software_update_carryover(campaign._state["frozen_identity"], live) is True

    # The Arm's pre-run records made on the campaign's earlier runtimes stay current
    # inside the re-arm's D-87 scope (eeg/runtime_carryover.py), and only there.
    frozen_runtime = campaign._state["frozen_identity"]["runtime_fingerprint"]
    assert runtime_carryover.record_runtime_current(frozen_runtime, NEW_RUNTIME) is False
    with runtime_carryover.paused_campaign_carryover(before_runtimes):
        for runtime in before_runtimes:
            assert runtime_carryover.record_runtime_current(runtime, NEW_RUNTIME) is True

    # Before the pair repeat: refused for the block only, not for the software change.
    before = campaign.rearm_resume_refusal(live)
    assert before is not None and before.startswith(BLOCK_REFUSAL), before

    # "Fresh contact scan and repeat the pair": the resolve route supersedes the pair
    # (campaign_pair_recovery hook) and clears the block when the fresh scan passed.
    block = boundary_contact.active_block(workspace)
    assert campaign.applies_to_block(block) is True
    record = campaign.recover_failed_pair(block)
    assert record["pair_start"] == 5 and record["pair_end"] == 6 and record["failed_run_index"] == 6
    assert boundary_contact.resolve_block_with_scan(workspace, passed=True) is not None
    assert boundary_contact.active_block(workspace) is None
    assert campaign._state["rerecord_slots"][:2] == [5, 6]

    # Then "Re-arm and resume": allowed on the new runtime with the fresh signature.
    assert campaign.rearm_resume_refusal(live) is None

    executor.outcomes[5] = {"status": "aborted", "run_id": "run_005_new", "reason_code": "x", "reason": "stop here"}

    async def resume():
        await campaign.continue_after_arm(operator_identity="Agent Test", live_identity=dict(live), commit="c" * 40)
        return await campaign.wait()

    paused = asyncio.run(resume())

    assert executor.executed[:1] == [5], executor.executed  # the pair is re-recorded from Run 5
    assert paused["frozen_identity"]["runtime_fingerprint"] == NEW_RUNTIME
    assert paused["frozen_identity"]["signature_id"] == NEW_SIGNATURE
    assert paused["runtime_updates"][-1]["to_runtime_fingerprint"] == NEW_RUNTIME
    assert campaign.carryover_runtimes() >= before_runtimes | {NEW_RUNTIME}
