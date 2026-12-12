"""Lane R-05b (2026-11-13): the walk's headset-page stand-in sends what the real page sends.

Both operator-walk gate commands aborted their first Run after PR #632 (R-05): the walk's
STUB-15 stand-in answered refresh requests but sent nothing while a retained window was open,
so the R-05 coverage rule labelled every window ``incomplete`` and two in a row escalated to a
Run abort. The real page (static/vr.html, static/vr_refresh.js) sends ``retained_passive``
every 500 ms, callback chunks of 256 frames, and a closing flush plus ``retained_window_closed``
marker. These tests pin the stand-in to that page code and show the R-05 rule still refuses
``adherent`` to a window whose coverage is genuinely missing. No threshold or rule is changed.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

import pytest

from emulators.quest_refresh import SyntheticQuestRefreshScenario
from tests.test_r05_r06_retained_coordinator import (
    RUN_ID,
    SESSION,
    _Clock,
    _coordinator,
    _verified_epoch,
)
from tests.walk_retained_page import (
    PAGE_MAX_TIMESTAMPS_PER_CHUNK,
    PAGE_RETAINED_INTERVAL_S,
    WalkRetainedPage,
)

ROOT = Path(__file__).resolve().parents[1]


def test_stand_in_constants_match_the_headset_page_source():
    html = (ROOT / "static" / "vr.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "vr_refresh.js").read_text(encoding="utf-8")
    interval = re.search(
        r"setInterval\(\(\) => \{\s*if\(refreshRetainedActive\) "
        r"refreshEvidenceClient\.retainedEvidence\(browserLifecycleEvidence\(\)\);\s*\}, (\d+)\)",
        html,
    )
    assert interval, "static/vr.html no longer sends retainedEvidence on an interval"
    assert int(interval.group(1)) / 1000.0 == PAGE_RETAINED_INTERVAL_S
    chunk = re.search(r"maximumTimestampsPerChunk:\s*(\d+)", js)
    assert chunk and int(chunk.group(1)) == PAGE_MAX_TIMESTAMPS_PER_CHUNK
    assert (
        "if(!refreshRetainedActive && retainedWasActive) refreshEvidenceClient.closeRetainedWindow();"
        in html
    ), "static/vr.html changed how it closes a retained window; update tests/walk_retained_page.py"
    assert "'retained_window_closed'" in js
    # pm297 F2: both retained-state messages use the page's retainedWindowOpen (mirrored by
    # tests/walk_retained_page.py retained_window_open).
    assert html.count("refreshRetainedActive = window.QuestRefreshEvidence.retainedWindowOpen(data);") == 2
    assert "return status === 'failed' && !!state.retained_started_at && !state.retained_ended_at;" in js


def _identity(revision: int) -> dict:
    return {
        "run_id": RUN_ID, "condition_id": f"condition-{revision}", "selection_revision": 1,
        "refresh_revision": revision, "request_id": f"request-{revision}",
        "browser_session_id": SESSION, "requested_target_rate_hz": 90,
    }


def _wire(coordinator, clock: _Clock | None = None) -> WalkRetainedPage:
    sequence = itertools.count()

    async def emit(evidence_type, fields, identity):
        await coordinator.ingest_browser_evidence(
            {"type": "quest_refresh_evidence.v1", "schema_version": "quest_refresh_evidence.v1",
             "evidence_type": evidence_type, "evidence_sequence": next(sequence), **identity, **fields},
            registered_browser_session_id=SESSION,
        )

    # the page clock runs with the coordinator's test clock (as performance.now() runs in real time)
    page_clock = (lambda: clock.now * 1000.0) if clock is not None else None
    page = WalkRetainedPage(emit, autorun=False, page_clock=page_clock)
    ws = coordinator.ws_manager
    real_broadcast = ws.broadcast

    async def broadcast(message, *args, **kwargs):
        await real_broadcast(message, *args, **kwargs)
        page.on_message(message)

    ws.broadcast = broadcast
    return page


async def _epoch(coordinator, page: WalkRetainedPage, revision: int):
    page.bind(
        _identity(revision), rate_hz=90.0,
        timestamps_ms=SyntheticQuestRefreshScenario(90, 90).evidence()["callback_timestamps_ms"],
    )
    result = await _verified_epoch(coordinator, revision)
    assert page.active, "the page opens its window on the coordinator's start broadcast"
    return result


async def _ticks(page: WalkRetainedPage, clock: _Clock, count: int) -> None:
    for _ in range(count):
        clock.now += PAGE_RETAINED_INTERVAL_S
        await page.tick()


@pytest.mark.asyncio
async def test_faithful_page_window_is_adherent_on_browser_evidence_and_sends_the_marker(tmp_path):
    clock = _Clock()
    coordinator = _coordinator(tmp_path, mode="emulator", clock=clock)
    page = _wire(coordinator, clock)
    await _epoch(coordinator, page, 1)
    await _ticks(page, clock, 20)  # a 10 s window at 90 Hz: 900 frames
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await page.drain()
    await coordinator.shutdown()
    assert final.retained_adherence_status == "adherent", final.invalidation_reasons
    coverage = final.threshold_status["retained_coverage"]
    assert coverage["source"] == "browser_retained_evidence"  # not the synthetic shortcut
    assert coverage["retained_passive_count"] == 20
    assert coverage["callback_chunk_count"] == 900 // PAGE_MAX_TIMESTAMPS_PER_CHUNK
    assert coverage["reasons"] == []
    assert not page.active
    assert final.threshold_status.get("retained_window_closed_marker_received") is True
    assert "retained_window_closed_marker_missing" not in final.post_decision_diagnostics


@pytest.mark.asyncio
async def test_two_faithful_windows_in_a_row_do_not_escalate(tmp_path):
    clock = _Clock()
    coordinator = _coordinator(tmp_path, mode="emulator", clock=clock)
    page = _wire(coordinator, clock)
    labels = []
    for revision in (1, 2):
        await _epoch(coordinator, page, revision)
        await _ticks(page, clock, 20)
        labels.append(await coordinator.finalize_retained(revision, post_audit_complete=True))
        await page.drain()
    await coordinator.shutdown()
    assert [r.retained_adherence_status for r in labels] == ["adherent", "adherent"]
    assert labels[-1].threshold_status["abort_run_requested"] is False
    assert labels[-1].threshold_status["failed_epoch_counts"]["consecutive_failed_epochs"] == 0


@pytest.mark.asyncio
async def test_page_silent_mid_window_is_still_incomplete_never_adherent(tmp_path):
    """R-05 coverage still binds: a page that goes quiet for longer than the freshness bound."""

    clock = _Clock()
    coordinator = _coordinator(tmp_path, mode="emulator", clock=clock)
    page = _wire(coordinator, clock)
    result = await _epoch(coordinator, page, 1)
    freshness = float(result.policy.thresholds["evidence_freshness_seconds"])
    await _ticks(page, clock, 8)
    clock.now += freshness + 1.0  # the page sends nothing (hidden tab, stalled socket)
    await _ticks(page, clock, 8)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await page.drain()
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_coverage_gap" in final.invalidation_reasons
    assert final.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1


@pytest.mark.asyncio
async def test_stand_in_without_its_retained_half_is_incomplete_never_adherent(tmp_path):
    """The pre-R-05b stand-in (no evidence while the window is open) is not adherent."""

    clock = _Clock()
    coordinator = _coordinator(tmp_path, mode="emulator", clock=clock)
    page = _wire(coordinator, clock)
    await _epoch(coordinator, page, 1)
    clock.now += 10.0  # no ticks
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await page.drain()
    await coordinator.shutdown()
    assert final.retained_adherence_status == "incomplete"
    assert "retained_window_passive_evidence_missing" in final.invalidation_reasons
    assert "retained_window_callback_evidence_missing" in final.invalidation_reasons


@pytest.mark.asyncio
async def test_pm297_page_keeps_its_window_open_after_an_in_window_failure(tmp_path):
    """pm297 F2: an in-window failure does not close the page's window.

    The page keeps sending passives until the label is final, then sends its closing flush and
    marker. The epoch still fails with its one real reason; no coverage gap and no lost marker
    are added to the record.
    """

    clock = _Clock()
    coordinator = _coordinator(tmp_path, mode="emulator", clock=clock)
    page = _wire(coordinator, clock)
    await _epoch(coordinator, page, 1)
    await _ticks(page, clock, 4)
    clock.now += 0.1
    await page._emit("retained_passive", {
        "document_visible": True, "immersive_session_active": True,
        "xr_callbacks_active": True, "scene_visual_state": "WHITE",
        "observed_nominal_rate_hz": 72.0, "callback_stopped": False,
        # D-161 / v6: every heartbeat carries the page clock and the open-receipt stamp
        "browser_monotonic_timestamp": clock.now * 1000.0,
        "retained_open_received_page_ms": page.open_received_ms,
        "evidence_provenance": "browser_retained_passive.v1",
    }, page.identity)
    assert await coordinator._store.finalize() is True
    await page.drain()
    assert coordinator.get(1).retained_adherence_status == "failed"
    assert page.active, "an in-window failure leaves the window open"
    await _ticks(page, clock, 16)
    final = await coordinator.finalize_retained(1, post_audit_complete=True)
    await page.drain()
    assert not page.active, "the page closes on the final label"
    assert await coordinator._store.finalize() is True
    await coordinator.shutdown()
    after = coordinator.get(1)
    assert final.retained_adherence_status == "failed"
    assert after.retained_adherence_status == "failed"
    assert after.invalidation_reasons == ["sustained_rate_departure"]
    assert after.threshold_status["retained_coverage"]["reasons"] == []
    assert after.threshold_status["retained_coverage"]["retained_passive_count"] == 21
    assert after.threshold_status.get("retained_window_closed_marker_received") is True
    assert after.threshold_status["failed_epoch_counts"]["total_failed_epochs"] == 1
