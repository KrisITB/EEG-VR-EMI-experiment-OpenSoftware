"""Lane 2b fix-forward (eeg-review on #547): F1 pair recovery during a re-record, F2 more_runs_follow, F3 ledger back-fill,
F4 TV re-records in the report, F5 duplicate deletion lock."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from eeg.campaign import CampaignOrchestrator
from tests.test_campaign_orchestrator import FakeExecutor

EV = ("sd_rerecord_abc.json", "sha256:" + "a" * 64)


def _block(run_id: str) -> dict:
    return {"blocked_after_run_id": run_id, "recorded_at": "2026-11-06T01:00:00Z", "channels": [3],
            "rule": "r", "next_action": "regel", "scientific_purpose": "TECHNICAL_VALIDATION"}


class BlockingExecutor(FakeExecutor):
    """Raises a boundary block after a chosen Run index completes (or fails)."""

    def __init__(self, block_after: int | None = None, fail_index: int | None = None, *, times: int = 1) -> None:
        super().__init__()
        self.block_after, self.fail_index, self.times = block_after, fail_index, times

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        armed = self.times > 0 and run_index == self.block_after
        if armed and run_index == self.fail_index:
            self.times -= 1
            self.block = _block(f"run-{run_index:02d}x")
            return {"status": "aborted", "run_id": f"run-{run_index:02d}x", "reason_code": "run_aborted", "reason": "scan"}
        run_id = f"run-{run_index:02d}b" if self.executed.count(run_index) > 1 else f"run-{run_index:02d}"
        if armed:
            self.times -= 1
            self.block = _block(run_id)
        return {"status": "completed", "run_id": run_id}


async def _finished(tmp_path, executor, n=8):
    campaign = CampaignOrchestrator(tmp_path, executor)
    await campaign.start(purpose="hardware_system_test", run_count=n)
    await campaign.wait()
    return campaign


@pytest.mark.parametrize("fails_to_complete", [False, True])
def test_f1_boundary_failure_during_a_rerecorded_pair_repeats_only_that_pair(tmp_path, fails_to_complete):
    async def scenario():
        executor = BlockingExecutor()
        campaign = await _finished(tmp_path, executor)
        assert campaign.status()["state"] == "complete"
        campaign.reopen_pair_for_sd_unusable(3, evidence_ref=EV[0], evidence_digest=EV[1])
        executor.executed.clear()
        executor.block_after, executor.fail_index = 3, (3 if fails_to_complete else None)
        executor.times = 1
        await campaign.continue_after_arm()
        await campaign.wait()
        block = executor.block
        assert campaign.status()["pause_reason_code"] is not None and block is not None
        record = campaign.recover_failed_pair(block)
        status = campaign.status()
        executor.block = None
        executor.executed.clear()
        executor.pair = "stopped"
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, record, status, final

    executor, record, status, final = asyncio.run(scenario())
    assert (record["pair_start"], record["pair_end"]) == (3, 4)  # never "pair 9-8"
    assert record["failed_run_index"] == 3
    assert status["rerecord_slots"] == [3, 4] and status["completed_runs"] == 8
    assert not {"run-05", "run-06", "run-07", "run-08"} & set(status["superseded_run_ids"])  # later Runs untouched
    assert status["run_ids"][4:] == ["run-05", "run-06", "run-07", "run-08"]
    assert executor.executed == [3, 4]  # odd then even, nothing else, nothing twice
    assert final["state"] == "complete" and final["rerecord_slots"] == [] and final["completed_runs"] == 8
    assert record.get("rerecord_context") is True


def test_f1_normal_forward_recovery_is_unchanged(tmp_path):
    async def scenario():
        executor = BlockingExecutor(block_after=4)
        campaign = await _finished(tmp_path, executor, n=6)
        record = campaign.recover_failed_pair(executor.block)
        return campaign.status(), record

    status, record = asyncio.run(scenario())
    assert (record["pair_start"], record["pair_end"]) == (3, 4) and "rerecord_context" not in record
    assert status["completed_runs"] == 2 and status["run_ids"] == ["run-01", "run-02"]


def test_f2_more_runs_follow_after_the_last_queued_slot_of_a_mid_campaign_reopen():
    from eeg.routes_campaign import more_runs_follow

    assert more_runs_follow(run_index=2, run_count=6, completed_runs=3, rerecord_slots=[1, 2]) is True  # Runs 4-6 still follow
    assert more_runs_follow(run_index=2, run_count=4, completed_runs=4, rerecord_slots=[2]) is False  # finished campaign
    assert more_runs_follow(run_index=1, run_count=4, completed_runs=4, rerecord_slots=[1, 2]) is True
    assert more_runs_follow(run_index=3, run_count=6, completed_runs=2, rerecord_slots=[]) is True
    assert more_runs_follow(run_index=6, run_count=6, completed_runs=5, rerecord_slots=[]) is False


def test_f2_the_executor_payload_carries_it(tmp_path):
    import inspect

    from eeg.routes_campaign import LiveCampaignExecutor

    source = inspect.getsource(LiveCampaignExecutor._execute_run)
    assert "more_runs_follow=more_runs_follow(" in source


def test_f5_crossed_duplicate_deletions_never_delete_both_copies(tmp_path):
    from eeg.protocols.sd_dropzone import SDDropzoneService

    dz = tmp_path / "sd_dropzone"
    dz.mkdir()
    (dz / "A.TXT").write_bytes(b"same")
    (dz / "B.TXT").write_bytes(b"same")
    start = threading.Barrier(2)
    results = []

    def go(name, keep):
        start.wait()
        try:
            SDDropzoneService(data_dir=tmp_path).delete_exact_duplicate(filename=name, duplicate_of=keep)
            results.append("deleted")
        except (FileNotFoundError, ValueError, OSError):
            results.append("refused")

    threads = [threading.Thread(target=go, args=("A.TXT", "B.TXT")), threading.Thread(target=go, args=("B.TXT", "A.TXT"))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["deleted", "refused"]
    assert len([p for p in dz.iterdir() if p.suffix == ".TXT"]) == 1
    log = (tmp_path / "sd_duplicate_deletions.jsonl").read_text().splitlines()
    assert len(log) == 1


def test_f5_retained_copy_is_rechecked_just_before_unlink(tmp_path, monkeypatch):
    from eeg.protocols import sd_dropzone
    from eeg.protocols.sd_dropzone import SDDropzoneService

    dz = tmp_path / "sd_dropzone"
    dz.mkdir()
    (dz / "A.TXT").write_bytes(b"same")
    (dz / "B.TXT").write_bytes(b"same")
    real = SDDropzoneService._append_duplicate_deletion_log

    def log_then_lose_the_kept_copy(self, row):
        real(self, row)
        (dz / "B.TXT").unlink()  # the retained copy vanishes after the verify and the log

    monkeypatch.setattr(SDDropzoneService, "_append_duplicate_deletion_log", log_then_lose_the_kept_copy)
    with pytest.raises((FileNotFoundError, ValueError)):
        SDDropzoneService(data_dir=tmp_path).delete_exact_duplicate(filename="A.TXT", duplicate_of="B.TXT")
    assert (dz / "A.TXT").is_file()
    rows = [json.loads(x) for x in (tmp_path / "sd_duplicate_deletions.jsonl").read_text().splitlines()]
    assert rows[-1]["status"] == "aborted_not_deleted"  # the log never claims a deletion that did not happen


def test_g1_tv_half_recorded_pair_is_finished_first_never_split(tmp_path):
    async def scenario():
        executor = FakeExecutor()
        executor.outcomes[6] = {"status": "aborted", "run_id": "run-06", "reason_code": "x", "reason": "x"}
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=8)
        await campaign.wait()  # Run 5 recorded, Run 6 interrupted
        # The pair interruption rule: Run 6 was interrupted after Run 5 ended, so the whole pair 5-6 is
        # recorded again (Run 5 kept as superseded); a paused campaign therefore never holds half a pair.
        status = campaign.status()
        assert status["completed_runs"] == 4 and status["superseded_run_ids"][-1] == "run-05"
        # Defensive: the half-recorded-pair refusal still holds if such a state were ever loaded.
        campaign._state.update(completed_runs=5, run_ids=status["run_ids"] + ["run-05"])
        from eeg.campaign import CampaignStateError

        with pytest.raises(CampaignStateError) as refused:
            campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        assert refused.value.reason_code == "pair_in_flight"
        assert campaign.status()["rerecord_slots"] == []
        # the in-flight pair's own odd Run may be reopened (it stays one pair)
        record = campaign.reopen_pair_for_sd_unusable(5, evidence_ref="b", evidence_digest="sha256:b")
        assert record["slots"] == [5]

    asyncio.run(scenario())


def test_g2_tv_reopen_is_serialised_with_the_resume_commit_and_other_state_saves(tmp_path):
    import inspect

    from eeg.campaign import CampaignOrchestrator as C

    async def scenario():
        campaign = await _finished(tmp_path, FakeExecutor(), n=4)
        done = threading.Event()
        errors = []

        def press():
            try:
                campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            done.set()

        with campaign._state_lock:  # a resume commit (or any state save) in progress
            t = threading.Thread(target=press)
            t.start()
            assert not done.wait(0.3)  # the press waits for it
        t.join(5)
        assert done.is_set() and not errors and campaign.status()["rerecord_slots"] == [1, 2]

    asyncio.run(scenario())
    resume = inspect.getsource(C.continue_after_arm)
    assert "with self._state_lock:" in resume and "self._launch()" in resume.split("with self._state_lock:")[1]


# ---------------------------------------------------------------- round 2 (eeg-review at 04c92227)
class BlockAfter(FakeExecutor):
    """Completes Runs normally; raises a boundary block after a chosen Run (completed or not)."""

    def __init__(self, block_after=None, abort_index=None, fail_once=None) -> None:
        super().__init__()
        self.block_after, self.abort_index = block_after, abort_index

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        if run_index == self.abort_index and self.executed.count(run_index) == 1:
            self.block = _block(f"run-{run_index:02d}x")
            return {"status": "aborted", "run_id": f"run-{run_index:02d}x", "reason_code": "run_aborted", "reason": "scan"}
        rid = f"run-{run_index:02d}" if self.executed.count(run_index) == 1 else f"run-{run_index:02d}b"
        if run_index == self.block_after and self.executed.count(run_index) == 1:
            self.block = _block(rid)
        return {"status": "completed", "run_id": rid}


def test_n1_reopen_is_refused_while_a_boundary_block_is_unresolved(tmp_path):
    from eeg.campaign import CampaignStateError

    async def scenario():
        executor = BlockAfter(abort_index=7)
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=8)
        await campaign.wait()
        assert campaign.status()["state"] == "paused" and executor.block is not None
        with pytest.raises(CampaignStateError) as refused:
            campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        assert refused.value.reason_code == "boundary_contact_blocked"
        assert campaign.status()["rerecord_slots"] == []
        record = campaign.recover_failed_pair(executor.block)  # the pair repeat still works
        assert (record["pair_start"], record["pair_end"]) == (7, 8)

    asyncio.run(scenario())


def test_n1_a_block_after_an_odd_run_never_records_the_even_run_twice(tmp_path):
    async def scenario():
        executor = BlockAfter(block_after=5)
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=8)
        await campaign.wait()
        assert campaign.status()["completed_runs"] == 5
        # a reopen of Run 5 BEFORE the block would be fine; here the block came first -> refused
        from eeg.campaign import CampaignStateError

        with pytest.raises(CampaignStateError):
            campaign.reopen_pair_for_sd_unusable(5, evidence_ref=EV[0], evidence_digest=EV[1])
        executor.block = None
        executor.block_after = None
        executor.executed.clear()
        executor.pair = "stopped"
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, final

    executor, final = asyncio.run(scenario())
    # The block paused the campaign after Run 5 ended and before Run 6: under the pair interruption rule the
    # whole pair 5-6 is recorded again on Resume (Run 5 kept as superseded). Run 6 is still recorded once.
    assert executor.executed == [5, 6, 7, 8] and len(final["run_ids"]) == 8
    assert final["superseded_run_ids"][-1] == "run-05"


def test_n1_recovery_in_a_rerecord_queues_only_slots_already_recorded(tmp_path):
    async def scenario():
        executor = BlockAfter()
        campaign = CampaignOrchestrator(tmp_path, executor)
        executor.abort_index = 5  # pause with Runs 1-4 done
        await campaign.start(purpose="hardware_system_test", run_count=8)
        await campaign.wait()
        executor.block = None
        executor.pair = "stopped"
        executor.abort_index = None
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
        executor.block_after = 2
        executor.executed.clear()
        executor.block = None
        await campaign.continue_after_arm()
        await campaign.wait()
        return executor, campaign

    executor, campaign = asyncio.run(scenario())
    status = campaign.status()
    assert executor.block is not None and status["completed_runs"] == 4
    record = campaign.recover_failed_pair(executor.block)
    assert record["failed_run_index"] == 2 and (record["pair_start"], record["pair_end"]) == (1, 2)
    after = campaign.status()
    assert after["rerecord_slots"] == [1, 2] and all(i <= after["completed_runs"] for i in after["rerecord_slots"])


def test_n2_a_half_rerecorded_pair_is_finished_before_another_pair_starts(tmp_path):
    async def scenario():
        executor = BlockAfter()
        campaign = CampaignOrchestrator(tmp_path, executor)
        await campaign.start(purpose="hardware_system_test", run_count=8)
        await campaign.wait()
        campaign.reopen_pair_for_sd_unusable(3, evidence_ref="a", evidence_digest="sha256:a")  # queue [3, 4]
        executor.abort_index = 4  # the even Run of the re-recorded pair aborts once
        executor.executed.clear()
        executor.block = None
        await campaign.continue_after_arm()
        await campaign.wait()
        # Run 4 left a boundary block, so the pair interruption rule waits for the Resume (the block's own
        # recovery may repeat the pair first).
        assert campaign.status()["rerecord_slots"] == [4]
        executor.block, executor.pair, executor.abort_index = None, "stopped", None
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref="b", evidence_digest="sha256:b")
        assert campaign.status()["rerecord_slots"] == [4, 1, 2]  # arrival order: 3-4 finishes first
        executor.executed.clear()
        await campaign.continue_after_arm()
        final = await campaign.wait()
        return executor, final

    executor, final = asyncio.run(scenario())
    # On Resume Run 4 was interrupted after the re-recorded Run 3 ended: Run 3 is queued again ahead of Run 4
    # (the whole pair is re-recorded), then pair 1-2.
    assert executor.executed == [3, 4, 1, 2] and final["state"] == "complete"


def test_n5_a_failed_unlink_writes_the_abort_line(tmp_path, monkeypatch):
    from eeg.protocols.sd_dropzone import SDDropzoneService

    dz = tmp_path / "sd_dropzone"
    dz.mkdir()
    (dz / "A.TXT").write_bytes(b"same")
    (dz / "B.TXT").write_bytes(b"same")
    real = Path.unlink

    def failing(self, *a, **k):
        if self.name == "A.TXT":
            raise PermissionError("read-only")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", failing)
    with pytest.raises(OSError):
        SDDropzoneService(data_dir=tmp_path).delete_exact_duplicate(filename="A.TXT", duplicate_of="B.TXT")
    rows = [json.loads(x) for x in (tmp_path / "sd_duplicate_deletions.jsonl").read_text().splitlines()]
    assert rows[-1]["status"] == "aborted_not_deleted" and (dz / "A.TXT").is_file()


def test_n4_the_report_read_path_never_writes_the_ledger(tmp_path):
    from eeg import tv_rerecord

    ledger = tv_rerecord.ledger_for(tmp_path, "unassigned")
    ev = tv_rerecord.context_root(tmp_path, "unassigned") / "sd_rerecord_evidence"
    ev.mkdir(parents=True)
    import hashlib

    body = json.dumps({"pair_id": "c/p", "generation": 1, "attempt_key": "k", "run_id": "run_001",
                       "reason_code": "sd_file_missing", "reason_text": "gone", "operator": "o",
                       "recorded_at": "2026-11-06T00:00:00+00:00"}, sort_keys=True).encode()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    (ev / "e.json").write_bytes(body)
    (tmp_path / "campaign_state.json").write_text(json.dumps(
        {"campaign_id": "c", "pair_rerecords": [{"evidence_ref": "e.json", "evidence_digest": digest}]}))
    rows = tv_rerecord.collect_pair_attempts(tmp_path, "unassigned", "c")  # read-only
    assert [r["reason_text"] for r in rows] == ["gone"]  # the lost row still shows in the report
    assert not (tv_rerecord.context_root(tmp_path, "unassigned") / "pair_attempts.json").exists()
    assert tv_rerecord.backfill_ledger(tmp_path, "unassigned", "c") == 1  # only a status read or press writes
    assert ledger.count("technical_validation", "c/p") == 1


def test_n4_a_tv_listing_file_sits_beside_the_main_one(tmp_path):
    from eeg import campaign_attempt_table, tv_rerecord

    tv_rerecord.ledger_for(tmp_path, "unassigned").record_attempt({
        "scope": "technical_validation", "pair_id": "c/p", "generation": 1, "attempt_key": "k", "run_id": "run_001",
        "reason_code": "declared_test_of_rerecord_flow",
        "reason_text": "Declared test of the re-record flow; not an objective failure.", "operator": "o",
        "redo_when": "at_next_sitting", "evidence_ref": "e", "evidence_digest": "sha256:1",
        "recorded_at": "2026-11-06T00:00:00+00:00"})
    campaign_attempt_table.write_outputs(tmp_path)
    text = (tmp_path / "pair_attempts_technical_validation.md").read_text(encoding="utf-8")
    assert "Declared test of the re-record flow; not an objective failure." in text
    assert "declared_test_of_rerecord_flow" not in text and "sd_file_missing" not in text  # no raw code is shown
    assert "| p |" in text and "c/p" not in text  # the pair name only, not the campaign key
    from eeg import pair_rerecord

    assert pair_rerecord.REPORT_NOTE in text


# ---------------------------------------------------------------- round 3 (N7, rollback)
def test_n7_a_reopen_racing_an_end_is_refused_once_the_end_has_started(tmp_path):
    from eeg.campaign import CampaignStateError

    class SlowRelease(FakeExecutor):
        async def release_between_runs(self):
            # a SD-button press lands here, during End's awaits
            try:
                self.campaign.reopen_pair_for_sd_unusable(1, evidence_ref=EV[0], evidence_digest=EV[1])
                self.raced = "accepted"
            except CampaignStateError as exc:
                self.raced = exc.reason_code
            return None

    async def scenario():
        executor = SlowRelease()
        campaign = CampaignOrchestrator(tmp_path, executor)
        executor.campaign = campaign
        await campaign.start(purpose="hardware_system_test", run_count=4)
        await campaign.wait()
        campaign.reopen_pair_for_sd_unusable(3, evidence_ref="a", evidence_digest="sha256:a")  # paused, End allowed
        queued_before = campaign.status()["rerecord_slots"]
        ended = await campaign.end()
        return executor, campaign, ended, queued_before

    executor, campaign, ended, queued_before = asyncio.run(scenario())
    assert executor.raced == "campaign_not_reopenable"
    assert ended["state"] == "ended" and ended["rerecord_slots"] == queued_before  # the race added nothing
    with pytest.raises(Exception):  # and an ended campaign stays closed
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref="z", evidence_digest="sha256:z")


def test_n7_the_ended_commit_is_one_locked_step(tmp_path):
    async def scenario():
        campaign = CampaignOrchestrator(tmp_path, FakeExecutor())
        await campaign.start(purpose="hardware_system_test", run_count=2)
        await campaign.wait()
        campaign.reopen_pair_for_sd_unusable(1, evidence_ref="a", evidence_digest="sha256:a")
        owned = []
        real = campaign._persist
        campaign._persist = lambda: (owned.append((campaign._state["state"], campaign._state_lock._is_owned())), real())[1]
        await campaign.end()
        return owned

    owned = asyncio.run(scenario())
    assert ("ended", True) in owned


def test_reopen_rolls_back_if_the_state_cannot_be_saved(tmp_path):
    from eeg.campaign import CampaignStateError

    async def scenario():
        campaign = await _finished(tmp_path, FakeExecutor(), n=4)
        before = campaign.status()
        real = campaign._persist

        def boom():
            raise OSError("disk full")

        campaign._persist = boom
        with pytest.raises(CampaignStateError) as refused:
            campaign.reopen_pair_for_sd_unusable(3, evidence_ref=EV[0], evidence_digest=EV[1])
        campaign._persist = real
        return refused.value.reason_code, before, campaign.status()

    code, before, after = asyncio.run(scenario())
    assert code == "campaign_state_not_saved"
    assert after["state"] == "complete" and after["rerecord_slots"] == [] and after["pair_rerecords"] == []
    assert after["run_ids"] == before["run_ids"] and after["superseded_run_ids"] == before["superseded_run_ids"]
