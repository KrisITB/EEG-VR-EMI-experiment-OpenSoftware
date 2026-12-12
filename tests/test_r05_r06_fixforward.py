"""PR #632 fix-forward tests (vr-review and software-review findings, 2026-11-12).

Lane R v6 port (2026-12-04): a long frame gap no longer fails an epoch (D-164), so the
late evidence that must still fail is a heartbeat reporting another display mode
(``sustained_rate_departure``, line 93's 0.5 Hz), and a missing close marker now leaves the
window incomplete (D-161 definition A). The late-judgement paths exercised are unchanged.

Each test names the finding it covers. They drive the real coordinator,
evidence store, result writer and retained monitor with fake device state
only (no hardware, no ADB, no server). Shapes follow the reviewers' probes
(``.scratch/probe_vr_review.py``, ``.scratch/sw_probe_test.py``).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import pathlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vr import refresh_verification as _rv
from vr.refresh_verification import QuestRefreshResultWriter

RESULT_WRITER_THREAD_PREFIX = getattr(_rv, "RESULT_WRITER_THREAD_PREFIX", "quest-refresh-result-writer")

_helpers = pathlib.Path(__file__).resolve().parent / "test_r05_r06_retained_coordinator.py"
_spec = importlib.util.spec_from_file_location("r05_r06_helpers", _helpers)
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


class _Quest:
    def emulator_status(self):
        return {}


def _run(run_id: str, run_dir: Path):
    return SimpleNamespace(run_id=run_id, run_dir=str(run_dir))


async def _adherent(tmp_path, *, clock=None, run_dir=None):
    # v6 (D-164): the window's frames must span it from the server's open decision, so the
    # window runs on a test clock and lasts 0.3 s; the clean chunk's 20 frames end at "now".
    clock = clock or H._Clock()
    coordinator = H._coordinator(run_dir or tmp_path, clock=clock, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    feed = H._Feed(coordinator, result)
    clock.now += 0.3
    await H._clean_window(feed)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    return coordinator, result, feed


def _record(run_dir: Path, revision: int = 1) -> dict:
    return json.loads((run_dir / "quest_refresh" / f"result_{revision:04d}.v1.json").read_text())


async def _closing_marker(feed):
    # v6 (D-161 definition A): the page stamps its close marker on its own clock; a marker
    # without that stamp cannot end the window (``retained_window_close_marker_timestamp_missing``).
    return await feed.send(feed._event(
        "retained_window_closed", evidence_provenance="browser_retained_window_closed.v1",
        browser_monotonic_timestamp=feed.coordinator.monotonic_now() * 1000.0,
    ))


# --- vr F1: late judgement ends at the page's closing marker ------------------

@pytest.mark.asyncio
async def test_f1_closing_flush_before_the_marker_still_fails_the_epoch(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)
    assert (await feed.passive(rate=72.0)).accepted  # the closing flush
    assert (await _closing_marker(feed)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    assert coordinator.get(1).retained_adherence_status == "failed"
    assert _record(tmp_path)["retained_adherence_status"] == "failed"


@pytest.mark.asyncio
async def test_f1_closing_flush_with_a_frame_gap_over_one_second_fails_the_epoch(tmp_path):
    # v6: a long gap is recorded only (D-164), but a gap over callback_stoppage_seconds
    # (1.0 s) in a late closing flush leaves the window's frame evidence incomplete, so
    # the epoch is no longer verified and counts as failed.
    clock = H._Clock()
    coordinator, _result, feed = await _adherent(tmp_path, clock=clock)
    gap_ms = 1100.0
    clock.now += (gap_ms + 20 * H.FRAME_MS) / 1000.0  # the flush's last frame is "now"
    assert (await feed.chunk(gap_ms=gap_ms)).accepted
    assert (await _closing_marker(feed)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "incomplete", after.invalidation_reasons
    assert "retained_frame_evidence_gap" in after.invalidation_reasons
    assert after.threshold_status["retained_window_verification"]["maximum_frame_gap_seconds"] > 1.0
    assert after.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1
    assert _record(tmp_path)["retained_adherence_status"] == "incomplete"


@pytest.mark.asyncio
async def test_f1_frames_after_the_closing_marker_are_a_diagnostic_only(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)
    assert (await _closing_marker(feed)).accepted
    assert (await feed.chunk(gap_ms=600.0)).accepted  # an auto-flush after the window
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "adherent"
    assert "late_retained_failure_after_finalize" not in after.invalidation_reasons
    # (D-164: the gapped frames are no failure reason, so no frame diagnostic is expected)
    assert "retained_evidence_after_window_closed:sustained_rate_departure" in after.post_decision_diagnostics
    assert _record(tmp_path)["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_evidence_after_the_closing_marker_never_moves_the_windows_clock_mapping(tmp_path):
    # Lane R defect found while porting this file to v6: the session's clock offsets were
    # updated when evidence was RECEIVED, so a chunk received after the close marker but
    # before the worker applied the marker changed the mapping the marker was judged with.
    # The offsets now advance in apply order, so the window is judged on its own evidence.
    clock = H._Clock()
    coordinator, _result, feed = await _adherent(tmp_path, clock=clock)
    mapping_before = coordinator._session_frame_offset_ms[H.SESSION]
    assert (await _closing_marker(feed)).accepted
    assert (await feed.chunk(gap_ms=600.0)).accepted  # a lower frame offset, after the marker
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    verification = after.threshold_status["retained_window_verification"]
    assert verification["page_minus_frame_clock_ms"] == pytest.approx(mapping_before)
    assert verification["incomplete_reasons"] == []
    assert after.retained_adherence_status == "adherent", after.invalidation_reasons


@pytest.mark.asyncio
async def test_f1_no_marker_late_judgement_ends_at_the_bound(tmp_path):
    clock = H._Clock()
    coordinator, _result, feed = await _adherent(tmp_path, clock=clock)
    clock.now += 5.5  # past finalization_timeout_seconds (5.0) after finalization
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "adherent"
    assert "retained_evidence_after_window_closed:sustained_rate_departure" in after.post_decision_diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("next_request_first", [False, True])
async def test_n1_closing_batch_after_the_next_request_still_fails_the_epoch(tmp_path, next_request_first):
    """N1 (vr re-review, probe 3): the conductor calls begin_request right after
    finalize_retained returns; the page's closing batch (in-window frames) and
    marker arrive after it. The closing batch must still be judged."""

    coordinator, _result, feed = await _adherent(tmp_path)
    if next_request_first:
        coordinator._refresh_revision = 1  # the helper inserted revision 1 directly
        await coordinator.begin_request(
            run_id=H.RUN_ID, condition_id="condition-2", sequence_index=1,
            requested_target_rate_hz=90, same_rate=True,
        )
    assert (await feed.passive(rate=72.0)).accepted  # closing batch, old identity
    assert (await _closing_marker(feed)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "failed"
    assert "late_retained_failure_after_finalize" in after.invalidation_reasons
    assert _record(tmp_path)["retained_adherence_status"] == "failed"


@pytest.mark.asyncio
async def test_n1_a_later_windows_evidence_never_relabels_an_older_epoch(tmp_path):
    coordinator, first, first_feed = await _adherent(tmp_path)
    second = await H._verified_epoch(coordinator, revision=2)
    second_feed = H._Feed(coordinator, second)
    second_feed.sequence = coordinator._store._expected.get(H.SESSION, 0)
    assert (await second_feed.passive(rate=72.0)).accepted  # a failure in window 2
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    assert first.retained_adherence_status == "adherent"
    assert second.retained_adherence_status == "failed"


@pytest.mark.asyncio
async def test_n2_closing_marker_is_saved_on_the_record(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)
    assert (await _closing_marker(feed)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    record = _record(tmp_path)
    assert record["threshold_status"]["retained_window_closed_marker_received"] is True
    assert record["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_n2_bound_passing_without_a_marker_leaves_the_window_incomplete(tmp_path):
    # v6 (D-161 definition A): no close marker means the window's end is unproven, so the
    # label changes to incomplete (it was a flag only before v6) and the record says why.
    coordinator = H._coordinator(tmp_path, quest=_Quest())

    async def instant(_seconds):
        await asyncio.sleep(0)

    coordinator._marker_watch_sleep = instant
    result = await H._verified_epoch(coordinator)
    await H._clean_window(H._Feed(coordinator, result))
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    for _ in range(200):  # wait (bounded) for the watcher, not a fixed number of turns
        if result.threshold_status.get("retained_window_closed_marker_missing") and not coordinator._marker_watch_tasks:
            break
        await asyncio.sleep(0.01)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    record = _record(tmp_path)
    assert record["threshold_status"]["retained_window_closed_marker_missing"] is True
    assert "retained_window_closed_marker_missing" in record["invalidation_reasons"]
    assert record["retained_adherence_status"] == "incomplete"


@pytest.mark.asyncio
async def test_n3_late_failure_after_a_later_epoch_was_labelled_skips_escalation(tmp_path):
    coordinator, first, first_feed = await _adherent(tmp_path)
    first.policy.thresholds["abort_on_first_failure"] = True
    second = await H._verified_epoch(coordinator, revision=2)
    second_feed = H._Feed(coordinator, second)
    second_feed.sequence = coordinator._store._expected.get(H.SESSION, 0)
    await H._clean_window(second_feed)
    assert (await coordinator.finalize_retained(2, post_audit_complete=True)).retained_adherence_status == "adherent"
    first_feed.sequence = coordinator._store._expected.get(H.SESSION, 0)
    assert (await first_feed.passive(rate=72.0)).accepted  # epoch 1's late window is still open
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    status = first.threshold_status
    assert first.retained_adherence_status == "failed"
    assert status["late_escalation_skipped_later_epoch_labelled"] is True
    assert status["abort_run_requested"] is False
    assert "late_escalation_recomputed" not in status


@pytest.mark.asyncio
async def test_f1_vr_probe_post_run_hitch_does_not_fail_the_finished_epoch(tmp_path):
    run_a, run_b = tmp_path / "runA", tmp_path / "runB"
    recorded = []
    coordinator, _result, feed = await _adherent(tmp_path, run_dir=run_a)
    manager = coordinator.protocol_manager
    manager.record_quest_refresh_result = lambda summary: recorded.append(
        (manager.active_run.run_id, summary["refresh_revision"], summary["retained_adherence_status"])
    )
    manager.record_manifest_event = lambda *_a, **_k: None
    manager.active_run = _run("run-B", run_b)
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    assert coordinator.get(1).retained_adherence_status == "adherent"
    assert recorded == []
    assert not any(path.is_file() for path in run_b.rglob("*"))


# --- vr F2 / software F1, F2: results are bound to their own Run --------------

@pytest.mark.asyncio
async def test_f2_sw_probe1_run_stopped_late_evidence_is_diagnostic_and_disk_unchanged(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)
    coordinator.protocol_manager.active_run = None  # the Run stopped
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    assert coordinator.get(1).retained_adherence_status == "adherent"
    assert _record(tmp_path)["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_f2_relabel_after_its_run_ended_is_recorded_as_unsaved(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)
    assert (await feed.passive(rate=72.0)).accepted  # arrives while the Run is active
    coordinator.protocol_manager.active_run = None  # ... and the Run stops before it is applied
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "failed"
    assert "result_not_persisted_run_not_active" in after.invalidation_reasons
    unsaved = after.threshold_status["unsaved_result_record"]
    assert unsaved["bound_run_id"] == H.RUN_ID and unsaved["active_run_id"] is None
    assert unsaved["retained_adherence_status"] == "failed"
    assert any(item["reason"] == "result_not_persisted_run_not_active" for item in coordinator._store.diagnostics)
    assert _record(tmp_path)["retained_adherence_status"] == "adherent"  # disk is Run A's last save


@pytest.mark.asyncio
async def test_f2_sw_probe2_nothing_lands_in_the_next_runs_directory(tmp_path):
    run_a, run_b = tmp_path / "runA", tmp_path / "runB"
    coordinator, _result, feed = await _adherent(tmp_path, run_dir=run_a)
    assert (await feed.passive(rate=72.0)).accepted
    coordinator.protocol_manager.active_run = _run("next-run", run_b)
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    assert not (run_b / "quest_refresh").exists()
    assert coordinator.get(1).threshold_status["unsaved_result_record"]["active_run_id"] == "next-run"


@pytest.mark.asyncio
async def test_f2_next_runs_first_request_retires_earlier_results(tmp_path):
    run_a, run_b = tmp_path / "runA", tmp_path / "runB"
    coordinator, result, feed = await _adherent(tmp_path, run_dir=run_a)
    coordinator.protocol_manager.active_run = _run("run-B", run_b)
    coordinator._refresh_revision = 1  # the helper inserted revision 1 directly
    await coordinator.begin_request(
        run_id="run-B", condition_id="b-1", sequence_index=0, requested_target_rate_hz=90, same_rate=True,
    )
    assert 1 not in coordinator._results and coordinator.get(1) is result
    ingestion = await feed.chunk(gap_ms=600.0)
    assert ingestion.accepted is False and ingestion.reason == "unknown_refresh_revision"
    await coordinator.shutdown()
    assert result.retained_adherence_status == "adherent"
    assert not (run_b / "quest_refresh" / "result_0001.v1.json").exists()


@pytest.mark.asyncio
async def test_f2_a_result_never_in_a_run_is_not_written_and_not_marked_unsaved():
    coordinator = H._coordinator(None, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    assert await coordinator._persist_result(result) is True
    await coordinator.shutdown()
    assert "unsaved_result_record" not in result.threshold_status


# --- vr F4: a late apply error is saved, not memory-only ----------------------

@pytest.mark.asyncio
async def test_f4_late_apply_failure_is_saved_and_counted(tmp_path):
    coordinator, _result, feed = await _adherent(tmp_path)

    def boom(*_args, **_kwargs):
        raise RuntimeError("apply boom")

    coordinator._adherence.observe = boom
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "incomplete"
    assert _record(tmp_path)["retained_adherence_status"] == "incomplete"
    assert after.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1


# --- vr F5 / software F3: a late relabel recomputes escalation ----------------

@pytest.mark.asyncio
async def test_f5_sw_probe4_late_failure_recomputes_abort(tmp_path):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    result.policy.thresholds["abort_on_first_failure"] = True
    feed = H._Feed(coordinator, result)
    await H._clean_window(feed)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.threshold_status["abort_run_requested"] is False
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    status = coordinator.get(1).threshold_status
    assert status["abort_run_requested"] is True
    assert status["late_escalation_recomputed"] is True
    assert _record(tmp_path)["threshold_status"]["abort_run_requested"] is True


@pytest.mark.asyncio
async def test_f5_late_failure_restores_the_consecutive_count(tmp_path):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    first = await H._verified_epoch(coordinator, revision=1)
    first_final = await coordinator.finalize_retained(1, post_audit_complete=True)  # silent: incomplete
    assert first_final.threshold_status["failed_epoch_counts"]["consecutive_failed_epochs"] == 1
    second = await H._verified_epoch(coordinator, revision=2)
    feed = H._Feed(coordinator, second)
    feed.sequence = coordinator._store._expected.get(H.SESSION, 0)
    await H._clean_window(feed)
    second_final = await coordinator.finalize_retained(2, post_audit_complete=True)
    assert second_final.retained_adherence_status == "adherent"
    assert second_final.threshold_status["failed_epoch_counts"]["consecutive_failed_epochs"] == 0
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize()
    await coordinator.shutdown()
    status = coordinator.get(2).threshold_status
    assert status["failed_epoch_counts"] == {"total_failed_epochs": 2, "consecutive_failed_epochs": 2}
    assert status["abort_run_requested"] is True  # maximum_consecutive_failed_epochs = 2
    assert first.retained_adherence_status == "incomplete"


# --- vr F6 / software F6: bounded close, surfaced failures, own thread --------

@pytest.mark.asyncio
async def test_f6_close_is_bounded_and_records_unsaved_writes(tmp_path, monkeypatch):
    def slow(_destination, _text):
        time.sleep(1.0)

    monkeypatch.setattr(QuestRefreshResultWriter, "_write_text", staticmethod(slow))
    seen = []
    writer = QuestRefreshResultWriter(write_timeout_s=5.0, close_timeout_s=0.1)
    writer.on_failure = seen.append
    first = writer.submit(tmp_path / "a.json", "1")
    second = writer.submit(tmp_path / "b.json", "2")
    started = time.perf_counter()
    await writer.close()
    # SW-N6: a 0.1 s cap against 1.0 s writes; the bound is 0.9 s below one write.
    assert time.perf_counter() - started < 0.9
    assert second.done() and second.result() is False
    assert first.done()
    assert any(item["error_type"] == "CloseTimeout" for item in writer.failures)
    assert seen == writer.failures


@pytest.mark.asyncio
async def test_f6_a_write_that_never_confirms_is_not_saved(tmp_path, monkeypatch):
    def hung(_destination, _text):
        time.sleep(0.4)

    monkeypatch.setattr(QuestRefreshResultWriter, "_write_text", staticmethod(hung))
    writer = QuestRefreshResultWriter(write_timeout_s=0.1, close_timeout_s=1.0)
    assert await writer.write(tmp_path / "a.json", "1") is False
    assert writer.failures[-1]["error_type"] == "WriteTimeout"
    await writer.close()


@pytest.mark.asyncio
async def test_f6_writer_failures_reach_the_store_diagnostics(tmp_path, monkeypatch):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)

    def failing(_destination, _text):
        raise OSError("disk full")

    monkeypatch.setattr(QuestRefreshResultWriter, "_write_text", staticmethod(failing))
    assert await coordinator._persist_result(result) is False
    await coordinator.shutdown()
    assert any(item["reason"] == "result_writer_failure" for item in coordinator._store.diagnostics)


@pytest.mark.asyncio
async def test_f6_writes_run_on_the_writers_own_thread(tmp_path):
    writer = QuestRefreshResultWriter()
    assert await writer.write(tmp_path / "a.json", "1") is True
    await writer.close()
    assert list(writer.write_threads)
    assert all(name.startswith(RESULT_WRITER_THREAD_PREFIX) for name in writer.write_threads)


# --- software F4: a cancelled write still answers its caller ------------------

@pytest.mark.asyncio
async def test_sw_f4_cancelled_worker_resolves_the_write_future(tmp_path, monkeypatch):
    original = QuestRefreshResultWriter._write_text
    monkeypatch.setattr(
        QuestRefreshResultWriter, "_write_text",
        staticmethod(lambda d, t: (time.sleep(1.0), original(d, t))),
    )
    writer = QuestRefreshResultWriter()
    future = writer.submit(tmp_path / "x.json", "1")
    queued = writer.submit(tmp_path / "y.json", "2")
    await asyncio.sleep(0.2)  # SW-N6: well inside the 1.0 s write
    writer._worker.cancel()
    assert await asyncio.wait_for(asyncio.shield(future), timeout=5.0) is False
    assert await asyncio.wait_for(asyncio.shield(queued), timeout=5.0) is False
    assert writer.failures[-1]["error_type"] == "Cancelled"


# --- software F5: a scheduled persist's error is surfaced and named -----------

@pytest.mark.asyncio
async def test_sw_f5_manifest_error_in_scheduled_persist_is_named(tmp_path):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)

    def boom(*_args, **_kwargs):
        raise OSError("manifest write failed")

    coordinator.protocol_manager.record_manifest_event = boom
    coordinator.attach_screenshot(1, {"status": "ok"})
    await coordinator.shutdown()
    assert "result_manifest_record_failure" in result.invalidation_reasons
    assert "evidence_apply_failure" not in result.invalidation_reasons


@pytest.mark.asyncio
async def test_sw_f5_scheduled_persist_task_exception_is_marked(tmp_path, monkeypatch):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("persist task broke")

    monkeypatch.setattr(coordinator, "_complete_persist", broken)
    coordinator.attach_screenshot(1, {"status": "ok"})
    await asyncio.sleep(0.05)
    await coordinator.shutdown()
    assert "result_persistence_task_failure" in result.invalidation_reasons
    assert result.threshold_status["result_persistence_failed"] is True


# --- software F7: R-06 handlers write off the loop thread (non-timing) --------

def _record_write_threads(monkeypatch):
    original = pathlib.Path.write_text
    threads: list[int] = []

    def tracking(self, *args, **kwargs):
        if self.name.startswith("result_"):
            threads.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", tracking)
    return threads


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["start_retained", "finalize_retained", "browser_disconnected"])
async def test_sw_f7_r06_handlers_write_results_off_the_loop_thread(tmp_path, monkeypatch, handler):
    threads = _record_write_threads(monkeypatch)
    loop_thread = threading.get_ident()
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    threads.clear()
    if handler == "start_retained":
        await coordinator.start_retained(1, {"condition_event_id": 1})
    elif handler == "finalize_retained":
        await coordinator.finalize_retained(1, post_audit_complete=True)
    else:
        coordinator._refresh_revision = 1
        await coordinator.browser_disconnected(browser_session_id=H.SESSION, run_id=H.RUN_ID)
    await coordinator.shutdown()
    assert threads, "the handler wrote no result record"
    assert loop_thread not in threads
    assert result.refresh_revision == 1


# --- software F8: ordering is checked on the written content ------------------

@pytest.mark.asyncio
async def test_sw_f8_slow_earlier_snapshot_never_overwrites_a_later_one(tmp_path, monkeypatch):
    original = pathlib.Path.write_text
    order: list[str] = []
    delays = iter([0.2])

    def variable_write(self, text, *args, **kwargs):
        if self.name.startswith("result_"):
            time.sleep(next(delays, 0.0))
            order.append(json.loads(text)["retained_adherence_status"])
        return original(self, text, *args, **kwargs)

    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    await H._clean_window(H._Feed(coordinator, result))
    monkeypatch.setattr(pathlib.Path, "write_text", variable_write)
    coordinator.attach_screenshot(1, {"status": "ok", "first": True})  # slow, snapshot taken now
    await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert order == ["active", "adherent"]
    record = _record(tmp_path)
    assert record["retained_adherence_status"] == "adherent"
    assert record["screenshot"] == {"status": "ok", "first": True}


# --- software re-review SW-N1: the manifest summary never says a stale adherent --

def _with_manifest(coordinator):
    seen = []
    coordinator.protocol_manager.record_quest_refresh_result = lambda summary: seen.append(dict(summary))
    coordinator.protocol_manager.record_manifest_event = lambda *_a, **_k: None
    return seen


async def _final_label_case(tmp_path, monkeypatch, *, fail):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    seen = _with_manifest(coordinator)
    result = await H._verified_epoch(coordinator)
    await H._clean_window(H._Feed(coordinator, result))
    await coordinator._store.finalize()
    original = pathlib.Path.write_text

    def write(self, *args, **kwargs):
        if self.name.startswith("result_"):
            if fail:
                raise OSError("disk full")
            time.sleep(0.4)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", write)
    coordinator._result_writer.write_timeout_s = 0.1
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    if fail:
        monkeypatch.undo()  # the corrective write can now land
    await coordinator.shutdown()
    monkeypatch.undo()
    disk = _record(tmp_path)["retained_adherence_status"]
    return final.retained_adherence_status, seen[-1], disk


@pytest.mark.asyncio
async def test_sw_n1_probe_a_timed_out_final_save_manifest_and_file_are_not_adherent(tmp_path, monkeypatch):
    memory, summary, disk = await _final_label_case(tmp_path, monkeypatch, fail=False)
    assert memory == "incomplete"
    assert summary["retained_adherence_status"] == "incomplete"
    assert "retained_result_persistence_failure" in summary["invalidation_reasons"]
    assert disk == "incomplete"  # the corrective write lands after the stale one


@pytest.mark.asyncio
async def test_sw_n1_probe_b_failed_final_save_manifest_is_not_adherent(tmp_path, monkeypatch):
    memory, summary, disk = await _final_label_case(tmp_path, monkeypatch, fail=True)
    assert memory == "incomplete"
    assert summary["retained_adherence_status"] == "incomplete"
    assert disk == "incomplete"


# --- SW-N2: late judgement is open while the final-label save is in flight -----

@pytest.mark.asyncio
async def test_sw_n2_probe_c_failure_during_the_final_label_save_fails_the_epoch(tmp_path, monkeypatch):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    feed = H._Feed(coordinator, result)
    await H._clean_window(feed)
    await coordinator._store.finalize()
    original = pathlib.Path.write_text

    def slow(self, *args, **kwargs):
        if self.name.startswith("result_"):
            time.sleep(0.3)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", slow)
    task = asyncio.create_task(coordinator.finalize_retained(1, post_audit_complete=True))
    await asyncio.sleep(0.1)  # the final-label save is in flight
    assert (await feed.passive(rate=72.0)).accepted
    await task
    await coordinator._store.finalize()
    await coordinator.shutdown()
    assert coordinator.get(1).retained_adherence_status == "failed"


# --- SW-N3: calls on a retired revision refuse with a named reason --------------

@pytest.mark.asyncio
async def test_sw_n3_probe_e_retired_revision_calls_refuse_by_name(tmp_path):
    coordinator, result, _feed = await _adherent(tmp_path)
    coordinator._retire_other_runs("some-other-run")
    assert coordinator.get(1) is result
    assert coordinator.attach_screenshot(1, {"status": "ok"}) is result
    assert await coordinator.finalize_retained(1, post_audit_complete=True) is result
    await coordinator.shutdown()
    assert result.retained_adherence_status == "adherent"
    assert "attach_screenshot_refused_result_retired" in result.post_decision_diagnostics
    assert "finalize_retained_refused_result_retired" in result.post_decision_diagnostics
    assert result.screenshot is None


# --- SW-N4: a manifest error on a conductor-awaited save is raised, as before ---

@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["start_retained", "finalize_retained"])
async def test_sw_n4_manifest_error_on_an_awaited_save_is_raised(tmp_path, handler):
    coordinator = H._coordinator(tmp_path, quest=_Quest())
    result = await H._verified_epoch(coordinator)
    await H._clean_window(H._Feed(coordinator, result))

    def boom(*_args, **_kwargs):
        raise OSError("manifest write failed")

    coordinator.protocol_manager.record_manifest_event = boom
    with pytest.raises(OSError, match="manifest write failed"):
        if handler == "start_retained":
            await coordinator.start_retained(1, {"condition_event_id": 1})
        else:
            await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert "result_manifest_record_failure" in result.invalidation_reasons
