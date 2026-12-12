"""RED tests for Astra R-05: retained-window evidence can miss the adherence label.

``QuestRefreshEvidenceStore._run`` awaits disk persistence before it applies an
accepted event (``on_event``). ``QuestRefreshCoordinator.finalize_retained``
neither drains that queue nor requires retained-window evidence coverage, and
``QuestRetainedAdherenceMonitor.observe`` ignores everything once the epoch is
no longer ``active``. These tests drive the production coordinator, store and
monitor with fake device state only (no hardware, no ADB, no server).

Each failure case has a control that applies the same event *before*
finalization and gets ``failed``, so the event itself is known to be a failure.
"""

from __future__ import annotations

import asyncio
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

RUN_ID = "astra-r05-run"
SESSION = "browser-main"
DISK_LATENCY_S = 0.4


class _WS:
    async def broadcast(self, *_args, **_kwargs):
        return None

    async def send_session(self, *_args, **_kwargs):
        return None


def _coordinator(run_dir: Path) -> QuestRefreshCoordinator:
    return QuestRefreshCoordinator(
        quest_service=SimpleNamespace(),
        vr_device=SimpleNamespace(
            state=SimpleNamespace(selected_mode=SimpleNamespace(value="real"))
        ),
        ws_manager=_WS(),
        protocol_manager=SimpleNamespace(
            active_run=SimpleNamespace(run_id=RUN_ID, run_dir=str(run_dir))
        ),
    )


def _verified_active_epoch(coordinator: QuestRefreshCoordinator, revision: int = 1) -> QuestRefreshResult:
    """A verified 90 Hz Main epoch whose post-epoch ADB audit will look clean."""

    policy = policy_profile("experiment1_main_refresh_adherence")
    evidence = SyntheticQuestRefreshScenario(90, 90).evidence()
    result = QuestRefreshResult(
        policy=policy,
        run_id=RUN_ID,
        condition_id=f"condition-{revision}",
        selection_revision=1,
        refresh_revision=revision,
        request_id=f"request-{revision}",
        browser_session_id=SESSION,
        requested_target_rate_hz=90,
        request_outcome="fulfilled",
        observed_nominal_rate_hz=90.0,
        callback_interval_summary=QuestCallbackCadenceAnalyzer().analyze(
            evidence["callback_timestamps_ms"], requested_rate_hz=90, policy=policy
        ),
        document_visible=True,
        immersive_session_active=True,
        xr_callbacks_active=True,
        scene_visual_state="WHITE",
        display_active=True,
        browser_visible_vr=True,
    )
    result.verified_active_rate_hz = 90.0
    # Post-epoch ADB snapshot: normal (90 Hz, awake, brightness unchanged).
    result.adb_active_mode_hz = 90.0
    result.headset_wake_state = "Awake"
    result.brightness_verified_at_start = True
    result.brightness_percent = 100
    result.continuous_brightness_observable = False
    result.threshold_status["brightness_percent_at_verification"] = 100
    coordinator._results[revision] = result
    coordinator._callback_timestamps[revision] = list(evidence["callback_timestamps_ms"])
    QuestRetainedAdherenceMonitor().start(result, marker_linkage={"condition_event_id": revision})
    last = float(evidence["callback_timestamps_ms"][-1])
    coordinator._retained_last_callback_timestamp[revision] = last
    return result


def _event(result: QuestRefreshResult, sequence: int, evidence_type: str, **fields) -> dict:
    return {
        "schema_version": "quest_refresh_evidence.v1",
        "evidence_type": evidence_type,
        "evidence_sequence": sequence,
        "browser_session_id": SESSION,
        "run_id": result.run_id,
        "condition_id": result.condition_id,
        "selection_revision": result.selection_revision,
        "request_id": result.request_id,
        "refresh_revision": result.refresh_revision,
        **fields,
    }


def _wrong_rate(result):
    return _event(
        result, 0, "retained_passive",
        document_visible=True, immersive_session_active=True,
        scene_visual_state="WHITE", observed_nominal_rate_hz=72.0,
        callback_stopped=False, evidence_provenance="browser_retained_passive.v1",
    )


def _callback_stop(result):
    return _event(
        result, 0, "retained_passive",
        document_visible=True, immersive_session_active=True,
        scene_visual_state="WHITE", observed_nominal_rate_hz=90.0,
        callback_stopped=True, evidence_provenance="browser_retained_passive.v1",
    )


def _delayed_last_chunk(coordinator, result):
    # The final callback chunk of the epoch: first callback 600 ms after the
    # previous one (a long gap, ~54 frames at 90 Hz), then normal cadence.
    previous = coordinator._retained_last_callback_timestamp[result.refresh_revision]
    start = previous + 600.0
    values = [start + i * (1000.0 / 90.0) for i in range(20)]
    return _event(
        result, 0, "callback_chunk",
        callback_timestamps_ms=values, callback_index_start=0,
        callback_index_end=len(values) - 1,
        browser_monotonic_timestamp=values[-1],
        evidence_provenance="webxr_animation_frame_callback.v1",
    )


def _slow_disk(monkeypatch):
    original = QuestRefreshEvidenceStore._append_line

    def slow_append(path, line):
        time.sleep(DISK_LATENCY_S)
        original(path, line)

    monkeypatch.setattr(QuestRefreshEvidenceStore, "_append_line", staticmethod(slow_append))


CASES = {
    "wrong_rate_72hz": lambda c, r: _wrong_rate(r),
    "callback_stop": lambda c, r: _callback_stop(r),
    # D-164 (pm340/pm341): a long gap is recorded per epoch, never failing on its own, so
    # ``_delayed_last_chunk`` is no longer a failing case (tests/test_v6_retained_window_rule.py).
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_control_same_event_applied_before_finalize_fails_epoch(tmp_path, case):
    """Control: with the event applied before finalization the epoch fails."""

    coordinator = _coordinator(tmp_path)
    result = _verified_active_epoch(coordinator)
    ingestion = await coordinator.ingest_browser_evidence(
        CASES[case](coordinator, result), registered_browser_session_id=SESSION
    )
    assert ingestion.accepted is True
    assert await coordinator._store.finalize() is True  # drained: event applied
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "failed", final.invalidation_reasons
    await coordinator.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_r05_accepted_failure_delayed_by_disk_is_not_lost_at_finalize(tmp_path, monkeypatch, case):
    """R-05: an accepted in-epoch failure still in the persistence queue must count."""

    _slow_disk(monkeypatch)
    coordinator = _coordinator(tmp_path)
    result = _verified_active_epoch(coordinator)
    ingestion = await coordinator.ingest_browser_evidence(
        CASES[case](coordinator, result), registered_browser_session_id=SESSION
    )
    assert ingestion.accepted is True
    # Post-epoch audit arrives while the event is still being written to disk.
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    status_at_finalize = final.retained_adherence_status
    assert await coordinator._store.finalize() is True  # the queued event is applied now
    status_after_drain = coordinator.get(1).retained_adherence_status
    await coordinator.shutdown()
    assert (status_at_finalize, status_after_drain) != ("adherent", "adherent"), (
        "accepted retained-window failure was ignored: finalize labelled the epoch "
        f"adherent and the drained event was dropped (reasons={final.invalidation_reasons})"
    )
    assert status_at_finalize != "adherent"


@pytest.mark.asyncio
async def test_r05_late_arriving_in_epoch_failure_is_not_silently_dropped(tmp_path):
    """R-05 late arrival: an in-epoch failure received after finalize leaves a trace."""

    coordinator = _coordinator(tmp_path)
    result = _verified_active_epoch(coordinator)
    # R-05 fix (lane r05-r06): a silent window can no longer finalize adherent
    # (see the silent-window test below), so this precondition now gives the
    # window real clean coverage first: a coordinator-recorded start, one
    # clean retained_passive and one clean callback chunk.
    await coordinator.start_retained(1, {"condition_event_id": 1})
    clean_passive = _event(
        result, 0, "retained_passive",
        document_visible=True, immersive_session_active=True,
        scene_visual_state="WHITE", observed_nominal_rate_hz=90.0,
        callback_stopped=False, evidence_provenance="browser_retained_passive.v1",
        # D-161 / v6: the page clock, and the page's receipt of the open message
        browser_monotonic_timestamp=1000.0, retained_open_received_page_ms=900.0,
    )
    previous = coordinator._retained_last_callback_timestamp[1]
    values = [previous + (i + 1) * (1000.0 / 90.0) for i in range(20)]
    clean_chunk = _event(
        result, 1, "callback_chunk",
        callback_timestamps_ms=values, callback_index_start=0,
        callback_index_end=len(values) - 1, browser_monotonic_timestamp=values[-1],
        evidence_provenance="webxr_animation_frame_callback.v1",
    )
    for clean in (clean_passive, clean_chunk):
        assert (await coordinator.ingest_browser_evidence(
            clean, registered_browser_session_id=SESSION
        )).accepted is True
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    late = _wrong_rate(result)
    late["evidence_sequence"] = 2
    ingestion = await coordinator.ingest_browser_evidence(
        late, registered_browser_session_id=SESSION
    )
    assert ingestion.accepted is True
    assert await coordinator._store.finalize() is True
    after = coordinator.get(1)
    await coordinator.shutdown()
    traced = (
        after.retained_adherence_status != "adherent"
        or any("retained" in str(item) for item in after.post_decision_diagnostics)
        or "sustained_rate_departure" in after.invalidation_reasons
    )
    assert traced, (
        "a 72 Hz retained_passive event accepted after finalization changed nothing and "
        "left no diagnostic; result stays adherent with no record of the contradiction"
    )


@pytest.mark.asyncio
async def test_r05_entirely_silent_retained_window_is_not_adherent(tmp_path):
    """R-05 silent window: zero retained evidence must not finalize adherent.

    The browser emits ``retained_passive`` every 500 ms (static/vr.html) and the
    policy declares ``callback_stoppage_seconds`` 1.0 and
    ``evidence_freshness_seconds`` 2.0 (vr/refresh_state.py), neither of which
    is enforced at retained finalization.
    """

    coordinator = _coordinator(tmp_path)
    _verified_active_epoch(coordinator)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await coordinator.shutdown()
    assert final.retained_adherence_status != "adherent", (
        "an epoch with no retained browser evidence at all finalized adherent "
        f"(reasons={final.invalidation_reasons})"
    )
