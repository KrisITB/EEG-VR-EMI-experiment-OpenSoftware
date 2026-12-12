"""R-05 / R-06 production-coordinator tests (lane r05-r06, 2026-11-12).

These drive the real ``QuestRefreshCoordinator``, evidence store, result
writer and retained monitor with fake device state only (no hardware, no ADB,
no server). They cover the PM ruling on Astra R-05/R-06:

* a drain barrier before the retained window is labelled;
* continuous retained-window coverage is required (missing coverage, queue
  loss, persistence failure or drain timeout => incomplete/failed, never
  adherent) -- the coverage rule is the safe default pending the human
  researcher's decision;
* late failures are kept, never discarded after a premature pass;
* result writes go through an ordered, tracked, off-loop writer, and a write
  failure still blocks success.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from emulators.quest_refresh import SyntheticQuestRefreshScenario
from vr.refresh_adherence import QuestRetainedAdherenceMonitor
from vr.refresh_state import QuestRefreshResult, policy_profile
from vr.refresh_verification import (
    QuestCallbackCadenceAnalyzer,
    QuestRefreshCoordinator,
    QuestRefreshEvidenceStore,
)

RUN_ID = "r05-r06-run"
SESSION = "browser-main"
FRAME_MS = 1000.0 / 90.0


class _WS:
    def __init__(self):
        self.messages: list[dict] = []

    async def broadcast(self, message, *_args, **_kwargs):
        self.messages.append(json.loads(message))

    async def send_session(self, *_args, **_kwargs):
        return None


class _Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def _coordinator(run_dir: Path | None, *, mode: str = "real", clock=None, quest=None) -> QuestRefreshCoordinator:
    kwargs = {}
    if clock is not None:
        kwargs["monotonic_clock"] = clock
    return QuestRefreshCoordinator(
        quest_service=quest or SimpleNamespace(),
        vr_device=SimpleNamespace(
            state=SimpleNamespace(selected_mode=SimpleNamespace(value=mode), selection_revision=1)
        ),
        ws_manager=_WS(),
        protocol_manager=SimpleNamespace(
            active_run=(SimpleNamespace(run_id=RUN_ID, run_dir=str(run_dir)) if run_dir else None)
        ),
        **kwargs,
    )


async def _verified_epoch(
    coordinator: QuestRefreshCoordinator, revision: int = 1, *, rate_hz: int = 90,
) -> QuestRefreshResult:
    policy = policy_profile("experiment1_main_refresh_adherence")
    evidence = SyntheticQuestRefreshScenario(rate_hz, rate_hz).evidence()
    result = QuestRefreshResult(
        policy=policy, run_id=RUN_ID, condition_id=f"condition-{revision}",
        selection_revision=1, refresh_revision=revision, request_id=f"request-{revision}",
        browser_session_id=SESSION, requested_target_rate_hz=rate_hz, request_outcome="fulfilled",
        observed_nominal_rate_hz=float(rate_hz),
        callback_interval_summary=QuestCallbackCadenceAnalyzer().analyze(
            evidence["callback_timestamps_ms"], requested_rate_hz=rate_hz, policy=policy
        ),
        document_visible=True, immersive_session_active=True, xr_callbacks_active=True,
        scene_visual_state="WHITE", display_active=True, browser_visible_vr=True,
    )
    result.verified_active_rate_hz = float(rate_hz)
    result.adb_active_mode_hz = float(rate_hz)
    result.headset_wake_state = "Awake"
    result.brightness_verified_at_start = True
    result.brightness_percent = 100
    result.continuous_brightness_observable = False
    result.threshold_status["brightness_percent_at_verification"] = 100
    coordinator._results[revision] = result
    coordinator._callback_timestamps[revision] = list(evidence["callback_timestamps_ms"])
    await coordinator.start_retained(revision, {"condition_event_id": revision})
    return result


class _Feed:
    """Browser-shaped retained evidence with a running sequence number."""

    def __init__(self, coordinator: QuestRefreshCoordinator, result: QuestRefreshResult):
        self.coordinator = coordinator
        self.result = result
        self.sequence = 0
        # v6 start-edge guard: the page stamps its receipt of the open message
        # (here, when the feed is made, right after the window opened).
        self.open_received_ms = coordinator.monotonic_now() * 1000.0

    def _event(self, evidence_type: str, **fields) -> dict:
        event = {
            "schema_version": "quest_refresh_evidence.v1",
            "evidence_type": evidence_type,
            "evidence_sequence": self.sequence,
            "browser_session_id": SESSION,
            "run_id": self.result.run_id,
            "condition_id": self.result.condition_id,
            "selection_revision": self.result.selection_revision,
            "request_id": self.result.request_id,
            "refresh_revision": self.result.refresh_revision,
            **fields,
        }
        self.sequence += 1
        return event

    async def send(self, event: dict):
        ingestion = await self.coordinator.ingest_browser_evidence(
            event, registered_browser_session_id=SESSION
        )
        return ingestion

    async def passive(self, *, rate: float = 90.0, stopped: bool = False):
        # D-161: the page stamps every heartbeat with its own clock; here the page clock
        # runs with the coordinator's, so page and server-arrival gaps are equal.
        return await self.send(self._event(
            "retained_passive", document_visible=True, immersive_session_active=True,
            scene_visual_state="WHITE", observed_nominal_rate_hz=rate,
            callback_stopped=stopped, evidence_provenance="browser_retained_passive.v1",
            browser_monotonic_timestamp=self.coordinator.monotonic_now() * 1000.0,
            retained_open_received_page_ms=self.open_received_ms,
        ))

    async def chunk(self, *, gap_ms: float = 0.0, count: int = 20):
        revision = self.result.refresh_revision
        previous = self.coordinator._retained_last_callback_timestamp[revision]
        start = previous + FRAME_MS + gap_ms
        values = [start + i * FRAME_MS for i in range(count)]
        return await self.send(self._event(
            "callback_chunk", callback_timestamps_ms=values, callback_index_start=0,
            callback_index_end=count - 1, browser_monotonic_timestamp=values[-1],
            # v6: the frames' scene clock, mapped so the last frame is "now" on the page clock
            frame_clock_offset_ms=self.coordinator.monotonic_now() * 1000.0 - values[-1],
            evidence_provenance="webxr_animation_frame_callback.v1",
        ))


async def _clean_window(feed: _Feed) -> None:
    assert (await feed.passive()).accepted
    assert (await feed.chunk()).accepted


@pytest.mark.asyncio
async def test_clean_covered_window_is_adherent_and_records_coverage(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    await _clean_window(_Feed(coordinator, result))
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    coverage = final.threshold_status["retained_coverage"]
    assert coverage["source"] == "browser_retained_evidence"
    assert coverage["drained"] is True
    assert coverage["retained_passive_count"] == 1
    assert coverage["callback_chunk_count"] == 1
    assert coverage["reasons"] == []
    record = json.loads((tmp_path / "quest_refresh" / "result_0001.v1.json").read_text())
    assert record["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_entirely_silent_window_is_incomplete_not_adherent(tmp_path):
    coordinator = _coordinator(tmp_path)
    await _verified_epoch(coordinator)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_passive_evidence_missing" in final.invalidation_reasons
    assert "retained_window_callback_evidence_missing" in final.invalidation_reasons
    assert final.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1


@pytest.mark.asyncio
async def test_passive_only_window_without_callback_chunk_is_incomplete(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    assert (await _Feed(coordinator, result).passive()).accepted
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert final.invalidation_reasons.count("retained_window_callback_evidence_missing") == 1


@pytest.mark.asyncio
async def test_coverage_gap_longer_than_freshness_is_incomplete(tmp_path):
    clock = _Clock()
    coordinator = _coordinator(tmp_path, clock=clock)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    clock.now += 0.5
    await _clean_window(feed)
    clock.now += 2.5  # silence longer than evidence_freshness_seconds (2.0)
    await feed.passive()
    clock.now += 0.5
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_coverage_gap" in final.invalidation_reasons
    assert final.threshold_status["retained_coverage"]["maximum_passive_gap_seconds"] == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_silence_between_last_evidence_and_window_end_is_incomplete(tmp_path):
    # v6 definition A (pm341): the window ends at the page's close marker, so the end
    # edge is the page-clock gap from the last heartbeat to that marker.
    clock = _Clock()
    coordinator = _coordinator(tmp_path, clock=clock)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    clock.now += 3.0
    provisional = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert provisional.retained_adherence_status == "adherent"  # the end is judged at the marker
    assert (await feed.send(feed._event(
        "retained_window_closed", browser_monotonic_timestamp=clock.now * 1000.0,
        evidence_provenance="browser_retained_window_closed.v1",
    ))).accepted
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    final = coordinator.get(1)
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_coverage_gap" in final.invalidation_reasons


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("send", "reason"),
    [
        (lambda feed: feed.passive(rate=72.0), "sustained_rate_departure"),
        (lambda feed: feed.passive(stopped=True), "callback_stream_timeout"),
    ],
    # D-164 (pm340/pm341): a long gap is recorded, never failing on its own, so it is no
    # longer one of these cases (tests/test_v6_retained_window_rule.py).
    ids=["wrong_rate", "callback_stop"],
)
async def test_in_window_failure_delayed_by_slow_disk_fails_the_epoch(tmp_path, monkeypatch, send, reason):
    original = QuestRefreshEvidenceStore._append_line

    def slow_append(path, line):
        time.sleep(0.3)
        original(path, line)

    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    monkeypatch.setattr(QuestRefreshEvidenceStore, "_append_line", staticmethod(slow_append))
    assert (await send(feed)).accepted
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "failed"
    assert reason in final.invalidation_reasons
    assert final.threshold_status["retained_coverage"]["drained"] is True


@pytest.mark.asyncio
async def test_late_failure_after_finalize_overrides_adherent_and_is_persisted(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "adherent"
    # A heartbeat sent before the page saw the window close reports a wrong display mode.
    # (D-164: a long gap in the final flush would be recorded only, so the late failure
    # here is a reported-mode departure.)
    assert (await feed.passive(rate=72.0)).accepted
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "failed"
    assert "late_retained_failure_after_finalize" in after.invalidation_reasons
    assert "sustained_rate_departure" in after.invalidation_reasons
    assert "late_retained_failure_after_finalize:sustained_rate_departure" in after.post_decision_diagnostics
    assert after.threshold_status["late_retained_relabel"] is True
    assert after.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1
    record = json.loads((tmp_path / "quest_refresh" / "result_0001.v1.json").read_text())
    assert record["retained_adherence_status"] == "failed"


@pytest.mark.asyncio
async def test_late_clean_evidence_after_finalize_changes_nothing(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    await coordinator.finalize_retained(1, post_audit_complete=True)
    await feed.chunk()
    await feed.passive()
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "adherent"
    assert not any("late_retained" in item for item in after.post_decision_diagnostics)


@pytest.mark.asyncio
async def test_late_failure_never_softens_an_incomplete_to_adherent(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "incomplete"
    await feed.passive(rate=72.0)
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    assert coordinator.get(1).retained_adherence_status == "failed"


@pytest.mark.asyncio
async def test_sequence_gap_inside_window_is_incomplete(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    feed.sequence += 3  # three browser events never arrived
    assert (await feed.passive()).incomplete is True
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_evidence_loss:missing_evidence_sequence" in final.invalidation_reasons


@pytest.mark.asyncio
async def test_evidence_persistence_failure_inside_window_is_incomplete(tmp_path, monkeypatch):
    def failing_append(_path, _line):
        raise OSError("disk full")

    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    monkeypatch.setattr(QuestRefreshEvidenceStore, "_append_line", staticmethod(failing_append))
    await _clean_window(feed)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_evidence_persistence_failure" in final.invalidation_reasons


@pytest.mark.asyncio
async def test_drain_timeout_is_incomplete_never_adherent(tmp_path, monkeypatch):
    original = QuestRefreshEvidenceStore._append_line

    def very_slow_append(path, line):
        time.sleep(0.4)
        original(path, line)

    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    assert await coordinator._store.finalize() is True
    # Test-only: shorten this store's drain limit so the test is fast. The
    # production policy value is not changed.
    short = policy_profile("descriptive_only")
    short.thresholds["finalization_timeout_seconds"] = 0.1
    coordinator._store.policy = short
    monkeypatch.setattr(QuestRefreshEvidenceStore, "_append_line", staticmethod(very_slow_append))
    await feed.passive()
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    status_at_finalize = final.retained_adherence_status
    await coordinator.shutdown()
    assert status_at_finalize == "incomplete"
    assert "retained_evidence_drain_timeout" in final.invalidation_reasons
    assert final.threshold_status["retained_coverage"]["drained"] is False


@pytest.mark.asyncio
async def test_retained_window_not_started_by_coordinator_is_incomplete(tmp_path):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    coordinator._retained_window_started_mono.clear()
    await _clean_window(_Feed(coordinator, result))
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_start_unrecorded" in final.invalidation_reasons


def _track_result_write_threads(monkeypatch, *, delay_s: float = 0.0, fail: bool = False):
    """Margin-safe R-06 check (no wall-clock bound): which thread wrote each result.

    The slow ``time.sleep`` stands in for a slow disk; the assertion is that it
    never ran on the event-loop thread, which holds however loaded the host is.
    """

    original = pathlib.Path.write_text
    threads: list[int] = []

    def tracked(self, *args, **kwargs):
        if self.name.startswith("result_"):
            threads.append(threading.get_ident())
            time.sleep(delay_s)
            if fail:
                raise OSError("disk full")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", tracked)
    return threads


@pytest.mark.asyncio
async def test_slow_writes_during_recording_run_off_the_loop_thread(tmp_path, monkeypatch):
    """A recording simulation: start, a stream of evidence, finalize, all with a slow disk."""

    threads = _track_result_write_threads(monkeypatch, delay_s=0.15)
    loop_thread = threading.get_ident()
    coordinator = _coordinator(tmp_path)

    async def recording():
        result = await _verified_epoch(coordinator)
        feed = _Feed(coordinator, result)
        for _ in range(4):
            await feed.passive()
            await feed.chunk()
            await asyncio.sleep(0.05)
        return await coordinator.finalize_retained(1, post_audit_complete=True)

    final = await recording()
    await coordinator.shutdown()
    assert threads and loop_thread not in threads, "a result write ran on the event-loop thread"
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    record = json.loads((tmp_path / "quest_refresh" / "result_0001.v1.json").read_text())
    assert record["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_result_write_failure_blocks_adherent_and_writes_off_the_loop_thread(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path)
    result = await _verified_epoch(coordinator)
    feed = _Feed(coordinator, result)
    await _clean_window(feed)
    threads = _track_result_write_threads(monkeypatch, delay_s=0.15, fail=True)
    loop_thread = threading.get_ident()
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert threads and loop_thread not in threads, "a result write ran on the event-loop thread"
    assert final.retained_adherence_status == "incomplete"
    assert "retained_result_persistence_failure" in final.invalidation_reasons
    assert final.threshold_status["result_persistence_failed"] is True
    assert final.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1
    assert coordinator._result_writer.failures


@pytest.mark.asyncio
async def test_start_write_failure_makes_window_incomplete(tmp_path, monkeypatch):
    def failing_write(self, *args, **kwargs):
        raise OSError("read-only")

    coordinator = _coordinator(tmp_path)
    monkeypatch.setattr(pathlib.Path, "write_text", failing_write)
    result = await _verified_epoch(coordinator)
    monkeypatch.undo()
    await _clean_window(_Feed(coordinator, result))
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_start_persistence_failure" in final.invalidation_reasons


@pytest.mark.asyncio
async def test_emulator_synthetic_path_is_covered_by_synthetic_state():
    """The deterministic emulator path (no headset) keeps its synthetic coverage."""

    from vr.quest_control import QuestService

    class Runner:
        def run(self, _args):
            return SimpleNamespace(stdout="", stderr="")

    quest = QuestService(Runner())
    quest.set_emulator(True)
    quest.emulator.browser_running = True
    quest.emulator.immersive = True
    coordinator = _coordinator(None, mode="emulator", quest=quest)
    request = await coordinator.begin_request(
        run_id="run-1", condition_id="condition-1", sequence_index=0,
        requested_target_rate_hz=90, same_rate=True,
    )
    snapshot = {
        "status": "ok", "refresh_rate": {"adb_active_mode_hz": 90.0},
        "display_active": True, "headset_wake_state": "Awake", "browser_visible_vr": True,
        "brightness_percent": 100, "continuous_brightness_observable": True,
    }
    await coordinator.add_headset_snapshot(request.refresh_revision, snapshot)  # start brightness
    verified = await coordinator.synthesize_emulator_evidence(request.refresh_revision)
    await coordinator.start_retained(verified.refresh_revision, {"semantic_marker": "CONDITION_START"})
    await coordinator.add_headset_snapshot(verified.refresh_revision, snapshot)  # post-epoch audit
    final = await coordinator.finalize_retained(verified.refresh_revision, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.threshold_status["retained_coverage"]["source"] == "synthetic_emulator_state"
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons


def test_monitor_mark_incomplete_holds_reason_while_active():
    result = QuestRefreshResult(policy=policy_profile("experiment1_main_refresh_adherence"))
    result.verified_active_rate_hz = 90.0
    monitor = QuestRetainedAdherenceMonitor()
    monitor.start(result, marker_linkage={})
    assert monitor.mark_incomplete(result, "retained_evidence_loss:x") is False
    assert result.retained_adherence_status == "active"  # later failures still count
    monitor.observe(result, {"browser_session_id": None, "refresh_revision": None, "callback_stopped": True})
    assert result.retained_adherence_status == "failed"


def test_result_writer_survives_a_new_event_loop(tmp_path):
    """A writer reused on a second loop must not strand its writes."""

    from vr.refresh_verification import QuestRefreshResultWriter

    writer = QuestRefreshResultWriter()
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    assert asyncio.run(writer.write(first, "1")) is True
    assert asyncio.run(asyncio.wait_for(writer.write(second, "2"), timeout=5.0)) is True
    assert first.read_text() == "1" and second.read_text() == "2"


# ---- pm297 (issue #588): retained-window labels after an in-window failure ----------------
#
# Run 1, epoch seq 1 (120 Hz): the headset dropped two single frames (17.4 and 17.2 ms, 0.61 s
# apart) inside one 256-frame chunk. Under the retained rule that is a genuine
# ``repeated_missed_frames`` failure. The record also carried ``callback_long_gap`` and
# ``late_retained_failure_after_finalize`` from a stale last-frame timestamp put in front of the
# closing flush (F1), plus a coverage gap and a lost closing marker because the page closed its
# window at the in-window ``failed`` (F2, page side; the page is modelled here as fixed: it keeps
# sending passives until the label is final, then sends its closing flush and marker). The
# timings below are a small derived copy of that epoch's shape (rate, two 17.3 ms intervals 0.61 s
# apart, 256-frame chunks every ~2.13 s, 2 Hz passives); no raw run record is used.

RATE_120 = 120
FRAME_120_MS = 1000.0 / RATE_120
CHUNK = 256  # static/vr_refresh.js DEFAULTS.maximumTimestampsPerChunk


class _Frames:
    """The headset's own frame clock: continues from the verification window, never re-seeded."""

    def __init__(self, last_ms: float):
        self.last = last_ms

    def take(self, count: int, *, drops_at: tuple[int, ...] = ()) -> list[float]:
        values = []
        for index in range(count):
            self.last += 17.3 if index in drops_at else FRAME_120_MS
            values.append(self.last)
        return values


async def _chunk_with_passives(feed: _Feed, clock: _Clock, values: list[float]) -> None:
    # ~2.13 s per 256-frame chunk at 120 Hz: four 0.5 s passives, then the chunk.
    for _ in range(4):
        clock.now += 0.5
        assert (await feed.passive(rate=float(RATE_120))).accepted
    clock.now += 0.13
    assert (await feed.send(feed._event(
        "callback_chunk", callback_timestamps_ms=values, callback_index_start=0,
        callback_index_end=len(values) - 1, browser_monotonic_timestamp=values[-1],
        frame_clock_offset_ms=clock.now * 1000.0 - values[-1],
        evidence_provenance="webxr_animation_frame_callback.v1",
    ))).accepted


@pytest.mark.asyncio
async def test_in_window_repeated_miss_is_recorded_not_failing_and_no_phantom_gap(tmp_path):
    # D-164 (pm340/pm341): the two single dropped frames are still found and recorded per
    # epoch, but no longer fail it; F1 (no phantom long gap from a stale frame) still holds.
    clock = _Clock()
    coordinator = _coordinator(tmp_path, clock=clock)
    result = await _verified_epoch(coordinator, rate_hz=RATE_120)
    feed = _Feed(coordinator, result)
    frames = _Frames(coordinator._retained_last_callback_timestamp[1])

    await _chunk_with_passives(feed, clock, frames.take(CHUNK))
    # Two single dropped frames 0.61 s (73 frames) apart, in one chunk.
    await _chunk_with_passives(feed, clock, frames.take(CHUNK, drops_at=(100, 173)))
    assert await coordinator._store.finalize() is True
    during = coordinator.get(1)
    assert during.retained_adherence_status == "active"
    assert during.invalidation_reasons == []
    assert during.threshold_status["retained_frame_gap_counts"]["repeated_missed_frames"] == 1

    for _ in range(3):  # the window carries on: continuous frames, passives keep coming
        await _chunk_with_passives(feed, clock, frames.take(CHUNK))
    clock.now += 0.5
    assert (await feed.passive(rate=float(RATE_120))).accepted
    clock.now += 0.4

    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    # The page closes on the final label: its closing flush (frames since the last chunk), then
    # the marker; both inside the late-judgement bound.
    clock.now += 0.05
    closing = frames.take(int(0.95 * RATE_120))
    assert (await feed.send(feed._event(
        "callback_chunk", callback_timestamps_ms=closing, callback_index_start=0,
        callback_index_end=len(closing) - 1, frame_clock_offset_ms=clock.now * 1000.0 - closing[-1],
        evidence_provenance="webxr_animation_frame_callback.v1",
    ))).accepted
    assert (await feed.send(feed._event(
        "retained_window_closed", browser_monotonic_timestamp=clock.now * 1000.0,
        evidence_provenance="browser_retained_window_closed.v1",
    ))).accepted
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()

    after = coordinator.get(1)
    assert after.retained_adherence_status == "adherent", after.invalidation_reasons
    assert "repeated_missed_frames" not in after.invalidation_reasons
    assert after.threshold_status["retained_frame_gap_counts"] == {"callback_long_gap": 0, "repeated_missed_frames": 1}
    assert not any("late_retained" in item for item in after.post_decision_diagnostics)
    assert after.threshold_status["retained_window_closed_marker_received"] is True
    assert after.threshold_status["retained_window_verification"]["incomplete_reasons"] == []
    assert after.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 0
    record = json.loads((tmp_path / "quest_refresh" / "result_0001.v1.json").read_text())
    assert record["retained_adherence_status"] == "adherent"


@pytest.mark.asyncio
async def test_late_chunk_after_in_window_failure_still_judged_on_its_own_frames(tmp_path):
    """F1 keeps the last-frame timestamp current; it never hides a real gap in a late chunk.

    D-164: the gap is still found and recorded (after the label), but no longer fails."""

    clock = _Clock()
    coordinator = _coordinator(tmp_path, clock=clock)
    result = await _verified_epoch(coordinator, rate_hz=RATE_120)
    feed = _Feed(coordinator, result)
    frames = _Frames(coordinator._retained_last_callback_timestamp[1])
    await _chunk_with_passives(feed, clock, frames.take(CHUNK, drops_at=(100, 173)))
    await _chunk_with_passives(feed, clock, frames.take(CHUNK))
    await coordinator.finalize_retained(1, post_audit_complete=True)
    frames.last += 600.0  # a real 600 ms stall before the closing flush
    assert (await feed.send(feed._event(
        "callback_chunk", callback_timestamps_ms=frames.take(10), callback_index_start=0,
        callback_index_end=9, evidence_provenance="webxr_animation_frame_callback.v1",
    ))).accepted
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert after.retained_adherence_status == "adherent"
    assert "callback_long_gap" not in after.invalidation_reasons
    observations = after.threshold_status["retained_frame_gap_observations"]
    assert any("callback_long_gap" in item["reasons"] and item["after_window_labelled"] for item in observations)
