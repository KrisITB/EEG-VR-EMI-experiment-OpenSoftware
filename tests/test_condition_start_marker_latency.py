"""CONDITION_START is sent at the host onset, not after whole-manifest rewrites.

Real Run 1 of the 6-Run TV campaign (attempt_31, 2026-11-07/08) sent the LSL
``CONDITION_START`` marker 35-516 ms (median 99 ms, rising through the Run)
after the host-recorded onset time. Between taking the onset time and sending
the marker the conductor recorded two manifest events, and each one rewrote the
whole ``protocol_runtime.json`` (6.8 MB by the end of a Run) on the event loop.

The fix keeps both events in the in-memory manifest at the same point, in the
same order and with the same content, and writes the file once, immediately
after the marker is sent (``ProtocolRunManager.deferred_manifest_write``). These
tests use a virtual clock that a manifest write advances, so a write placed
between the onset and the marker shows up as marker lateness.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.protocols.run_manager as run_manager_module
from eeg.protocol_execution import ProtocolConductor, _timed_sequence_intervals
from eeg.protocols.run_manager import ProtocolRunManager
from tests.test_main_refresh_settling import (
    RecordingRuntime,
    SemanticStub,
    VirtualClock,
    _main_plan,
)

pytestmark = pytest.mark.tier1

#: A manifest write costs this much virtual time plus WRITE_COST_PER_EVENT_S per
#: event already in the manifest (the real cost grows with the file).
WRITE_BASE_COST_S = 0.100
WRITE_COST_PER_EVENT_S = 0.001
#: CONDITION_START must leave within this of the host onset (virtual time).
MARKER_BOUND_S = 0.005


class _Manager(ProtocolRunManager):
    """The real run manager on a bare run directory, with a cheap status()."""

    def status(self) -> dict:  # the conductor broadcasts it; not under test
        return {"active": True}


class _Board:
    """Like BoardManager.push_marker: stamp, then hand to the protocol recorder."""

    def __init__(self, clock: VirtualClock, manager: ProtocolRunManager, timeline: list) -> None:
        self.clock = clock
        self.manager = manager
        self.timeline = timeline

    def push_marker(self, marker: str) -> float:
        ts = self.clock.now()
        marker_type, raw = marker.split(":", 1)
        self.timeline.append((marker_type, ts, json.loads(raw)))
        self.manager.write_marker(ts, marker)
        return ts


def _slow_writes(monkeypatch, clock: VirtualClock, manager: ProtocolRunManager, writes: list,
                 before_write=None):
    real = run_manager_module.atomic_write_json

    def slow_atomic_write_json(path, value, *args, **kwargs):
        if Path(path).name == "run_manifest.json" or Path(path).name == "protocol_runtime.json":
            if before_write is not None:
                before_write(value)
            events = len(manager._manifest.get("events") or [])
            clock.value += WRITE_BASE_COST_S + WRITE_COST_PER_EVENT_S * events
            writes.append((clock.value, [e.get("type") for e in value.get("events") or []]))
        return real(path, value, *args, **kwargs)

    monkeypatch.setattr(run_manager_module, "atomic_write_json", slow_atomic_write_json)


async def _run_main(tmp_path: Path, monkeypatch, rates=(72, 90, 90, 120), before_write=None):
    clock = VirtualClock()
    timeline: list = []
    manager = _Manager(base_dir=tmp_path / "data")
    run_dir = tmp_path / "data" / "run"
    run_dir.mkdir(parents=True)
    manager.active_run = SimpleNamespace(run_dir=run_dir, run_id="main-refresh-test")
    manager._manifest = {
        "run_id": "main-refresh-test",
        "hypothesis_name": "aliasing_nyquist_proof",
        "run_dir": str(run_dir),
        "events": [],
    }
    writes: list = []
    _slow_writes(monkeypatch, clock, manager, writes, before_write)
    runtime = RecordingRuntime(clock, timeline)
    conductor = ProtocolConductor(
        manager, _Board(clock, manager, timeline), runtime,
        monotonic_clock=clock.now, deadline_sleep=clock.sleep,
    )
    conductor._semantic_transmitter = SemanticStub()

    async def capture_epoch(_plan, block, *, refresh_context=None):
        return {
            "capture_status": "completed", "capture_attempted": True,
            "capture_completed": True, "capture_failed": False,
            "omitted_by_policy": False,
            "refresh_revision": (refresh_context or {}).get("refresh_revision"),
        }

    conductor._capture_epoch_screenshot = capture_epoch
    plan = _main_plan(rates)
    conductor._plan = plan
    conductor._initialize_timing_qc(plan)
    for interval in _timed_sequence_intervals(plan):
        await conductor._run_timed_interval(plan, interval)
    host_events = [
        json.loads(line)
        for line in (run_dir / "host_events" / "condition_events.v2.jsonl").read_text().splitlines()
    ]
    return manager, timeline, host_events, writes


@pytest.mark.asyncio
async def test_condition_start_marker_is_sent_at_the_onset_even_when_manifest_writes_are_slow(
    tmp_path, monkeypatch
):
    manager, timeline, host_events, writes = await _run_main(tmp_path, monkeypatch)
    starts = [e for e in host_events if e["event_type"] == "CONDITION_START"]
    markers = [(ts, p) for kind, ts, p in timeline if kind == "CONDITION_START"]
    assert len(starts) == len(markers) == 4
    assert writes, "the slow-write fixture must have been exercised"
    for event, (marker_ts, payload) in zip(starts, markers):
        assert payload["host_condition_event_id"] == event["host_condition_event_id"]
        lag = marker_ts - float(event["host_monotonic_time"])
        assert 0.0 <= lag < MARKER_BOUND_S, (
            f"CONDITION_START for sequence {event['sequence_index']} left {lag * 1000:.1f} ms "
            "after the host onset"
        )


@pytest.mark.asyncio
async def test_onset_events_keep_their_order_before_the_marker_and_reach_disk_with_it(
    tmp_path, monkeypatch
):
    manager, _timeline, _host, writes = await _run_main(tmp_path, monkeypatch)
    kinds = [event["type"] for event in manager._manifest["events"]]
    start_positions = [i for i, kind in enumerate(kinds) if kind == "CONDITION_START"]
    assert len(start_positions) == 4
    for position in start_positions:
        # Same in-memory order as before the fix: both onset events, then the marker.
        assert kinds[position - 2: position] == [
            "compact_evidence_completion_boundary", "quest_refresh_upcoming_epoch_ready",
        ]
        assert manager._manifest["events"][position - 1]["payload"]["marker_pending"] is False
    # Each onset produces exactly one write, and that write already holds both
    # onset events and the CONDITION_START marker event (nothing is left only in memory).
    onset_writes = [
        types for _t, types in writes
        if types and types[-1] == "CONDITION_START"
    ]
    assert len(onset_writes) == 4
    for types in onset_writes:
        assert types[-3:] == [
            "compact_evidence_completion_boundary", "quest_refresh_upcoming_epoch_ready",
            "CONDITION_START",
        ]
    on_disk = json.loads((manager.active_run.run_dir / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]][: len(kinds)] == kinds[: len(on_disk["events"])]


def _condition_rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "data" / "run" / "host_events" / "condition_events.v2.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _onset_sequence(value: dict):
    """The sequence index if this manifest write is an onset's held write."""

    events = value.get("events") or []
    if events and events[-1].get("type") == "CONDITION_START":
        return events[-1].get("sequence_index")
    return None


@pytest.mark.asyncio
async def test_host_condition_start_row_is_appended_before_the_held_manifest_write(
    tmp_path, monkeypatch
):
    seen: list = []

    def before_write(value):
        sequence = _onset_sequence(value)
        if sequence is None:
            return
        write_started = datetime.now(timezone.utc)
        rows = [
            row for row in _condition_rows(tmp_path)
            if row["event_type"] == "CONDITION_START" and row["sequence_index"] == sequence
        ]
        seen.append((sequence, rows, write_started))

    manager, _timeline, _host, _writes = await _run_main(
        tmp_path, monkeypatch, before_write=before_write
    )
    assert [sequence for sequence, _rows, _t in seen] == [0, 1, 2, 3]
    for sequence, rows, write_started in seen:
        # The authoritative row is already on disk when the held write begins ...
        assert len(rows) == 1, f"no CONDITION_START row for {sequence} before the held write"
        # ... so its observed_at is not pushed back by the write.
        assert datetime.fromisoformat(rows[0]["observed_at"]) <= write_started
    # The `files` key the append sets lands in the same held write.
    on_disk = json.loads((manager.active_run.run_dir / "run_manifest.json").read_text())
    assert on_disk["files"]["host_condition_events"] == "host_events/condition_events.v2.jsonl"


@pytest.mark.asyncio
async def test_host_condition_start_row_survives_a_failed_held_write(tmp_path, monkeypatch):
    def before_write(value):
        if _onset_sequence(value) == 0:
            raise OSError("disk failed during the held manifest write")

    with pytest.raises(OSError, match="held manifest write"):
        await _run_main(tmp_path, monkeypatch, before_write=before_write)
    starts = [row for row in _condition_rows(tmp_path) if row["event_type"] == "CONDITION_START"]
    assert [row["sequence_index"] for row in starts] == [0]


def test_deferred_write_coalesces_into_one_identical_write(tmp_path, monkeypatch):
    monkeypatch.setattr(run_manager_module, "_now", lambda: "2026-11-08T00:00:00+00:00")

    def manager_at(directory: Path) -> ProtocolRunManager:
        directory.mkdir(parents=True)
        manager = ProtocolRunManager(base_dir=directory)
        manager.active_run = SimpleNamespace(run_dir=directory)
        manager._manifest = {"run_id": "r", "events": [{"type": "earlier"}]}
        return manager

    plain = manager_at(tmp_path / "plain")
    plain.record_manifest_event("a", {"x": 1})
    plain.record_manifest_event("b", {"radio_link_recovery": None, "y": [1, 2]})

    deferred = manager_at(tmp_path / "deferred")
    real = run_manager_module.atomic_write_json
    calls: list = []
    monkeypatch.setattr(
        run_manager_module, "atomic_write_json",
        lambda path, value, *a, **k: (calls.append(path), real(path, value, *a, **k)),
    )
    target = tmp_path / "deferred" / "run_manifest.json"
    with deferred.deferred_manifest_write():
        first = deferred.record_manifest_event("a", {"x": 1})
        deferred.record_manifest_event("b", {"radio_link_recovery": None, "y": [1, 2]})
        assert calls == [] and not target.exists()
        assert first["type"] == "a"  # the returned entry is unchanged
    assert calls == [target]
    # Byte-identical apart from the run directory each manager records.
    plain_bytes = (tmp_path / "plain" / "run_manifest.json").read_bytes()
    assert target.read_bytes() == plain_bytes.replace(
        str(tmp_path / "plain").encode(), str(tmp_path / "deferred").encode()
    )


def test_deferred_write_nests_flushes_on_error_and_skips_when_nothing_changed(tmp_path, monkeypatch):
    manager = ProtocolRunManager(base_dir=tmp_path)
    manager.active_run = SimpleNamespace(run_dir=tmp_path)
    manager._manifest = {"run_id": "r", "events": []}
    real = run_manager_module.atomic_write_json
    calls: list = []
    monkeypatch.setattr(
        run_manager_module, "atomic_write_json",
        lambda path, value, *a, **k: (calls.append(path), real(path, value, *a, **k)),
    )
    with manager.deferred_manifest_write():
        pass
    assert calls == []

    with manager.deferred_manifest_write():
        with manager.deferred_manifest_write():
            manager.record_manifest_event("inner")
        assert calls == []  # only the outermost span writes
        manager.record_manifest_event("outer")
    assert len(calls) == 1

    with pytest.raises(RuntimeError):
        with manager.deferred_manifest_write():
            manager.record_manifest_event("before_error")
            raise RuntimeError("marker send failed")
    assert len(calls) == 2  # the pending write is still made on the way out
    on_disk = json.loads((tmp_path / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == ["inner", "outer", "before_error"]
    # Outside a span every write is immediate, as before.
    manager.record_manifest_event("after")
    assert len(calls) == 3
