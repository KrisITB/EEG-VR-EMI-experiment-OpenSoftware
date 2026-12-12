"""No whole-manifest rewrite between FILTER_ISOLATION_GUARD_START and REFRESH_STABILIZATION_START.

TV campaign Runs 1-2 (2026-11-08/09): ``record_manifest_event`` rewrote the
whole, growing (4-7 MB) ``raw/host_events/protocol_runtime.json`` on the event
loop for ``filter_isolation_guard_completed``, between the
``FILTER_ISOLATION_GUARD_END`` marker and the ``REFRESH_STABILIZATION_START``
marker that is due at the same instant. Each rewrite held the loop 0.4-1.0 s
and made the stabilization start 130-420 ms late.

The fix records the two guard events in the in-memory manifest at the same
point, in the same order and with the same content, but holds the file write
(``ProtocolRunManager.record_manifest_event_held``). The held events reach disk
with the next whole-manifest write: the ``inter_epoch_stabilization`` event
written right after the ``REFRESH_STABILIZATION_START`` marker, the explicit
flush after the last interval, or the stop() write. These tests use the
virtual clock of ``test_condition_start_marker_latency`` that a manifest write
advances, so a write placed between two markers shows up as marker lateness.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.protocol_execution.conductor as conductor_module
import eeg.protocols.marker_tracker as marker_tracker_module
import eeg.protocols.run_manager as run_manager_module
from eeg.protocol_execution import ProtocolConductor, _timed_sequence_intervals
from eeg.protocols.run_manager import ProtocolRunManager
from tests.test_condition_start_marker_latency import _Board, _Manager
from tests.test_main_refresh_settling import (
    RecordingRuntime,
    SemanticStub,
    VirtualClock,
    _main_plan,
)

pytestmark = pytest.mark.tier1

WRITE_BASE_COST_S = 0.100
WRITE_COST_PER_EVENT_S = 0.001
#: REFRESH_STABILIZATION_START is due at the guard end; it must leave within this.
TRANSITION_BOUND_S = 0.005
FIXED_NOW = "2026-11-09T00:00:00+00:00"
#: Captured once, so a second _run_sequence in one test does not wrap the first.
_REAL_ATOMIC_WRITE_JSON = run_manager_module.atomic_write_json


async def _run_sequence(root: Path, monkeypatch, *, write_cost: bool, rates=(72, 90, 90)):
    clock = VirtualClock()
    timeline: list = []
    manager = _Manager(base_dir=root / "data")
    run_dir = root / "data" / "run"
    run_dir.mkdir(parents=True)
    manager.active_run = SimpleNamespace(run_dir=run_dir, run_id="main-refresh-test")
    manager._manifest = {
        "run_id": "main-refresh-test",
        "hypothesis_name": "aliasing_nyquist_proof",
        "run_dir": str(run_dir),
        "events": [],
    }
    real = _REAL_ATOMIC_WRITE_JSON

    def timed_write(path, value, *args, **kwargs):
        if Path(path).name in {"run_manifest.json", "protocol_runtime.json"}:
            if write_cost:
                events = len(manager._manifest.get("events") or [])
                clock.value += WRITE_BASE_COST_S + WRITE_COST_PER_EVENT_S * events
            timeline.append((
                "MANIFEST_WRITE", clock.value,
                {"types": [e.get("type") for e in value.get("events") or []]},
            ))
        return real(path, value, *args, **kwargs)

    monkeypatch.setattr(run_manager_module, "atomic_write_json", timed_write)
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
    return manager, conductor, timeline, run_dir


def _marker_times(timeline, kind):
    return [ts for name, ts, _p in timeline if name == kind]


@pytest.mark.asyncio
async def test_stabilization_start_leaves_at_the_guard_end_even_when_manifest_writes_are_slow(
    tmp_path, monkeypatch
):
    _manager, _conductor, timeline, _run_dir = await _run_sequence(
        tmp_path, monkeypatch, write_cost=True
    )
    guard_ends = _marker_times(timeline, "FILTER_ISOLATION_GUARD_END")
    stab_starts = _marker_times(timeline, "REFRESH_STABILIZATION_START")
    assert len(guard_ends) == 3 and len(stab_starts) == 2
    assert any(name == "MANIFEST_WRITE" for name, _t, _p in timeline), "slow writes not exercised"
    for guard_end, stab_start in zip(guard_ends, stab_starts):
        lag = stab_start - guard_end
        assert 0.0 <= lag < TRANSITION_BOUND_S, (
            f"REFRESH_STABILIZATION_START left {lag * 1000:.1f} ms after the guard end"
        )


@pytest.mark.asyncio
async def test_no_manifest_write_from_guard_start_to_stabilization_start_and_held_events_reach_disk(
    tmp_path, monkeypatch
):
    manager, _conductor, timeline, run_dir = await _run_sequence(
        tmp_path, monkeypatch, write_cost=True
    )
    names = [name for name, _t, _p in timeline]
    guard_starts = [i for i, name in enumerate(names) if name == "FILTER_ISOLATION_GUARD_START"]
    stab_starts = [i for i, name in enumerate(names) if name == "REFRESH_STABILIZATION_START"]
    for start, stab in zip(guard_starts, stab_starts):
        assert stab > start
        between = names[start:stab]
        assert "MANIFEST_WRITE" not in between, (
            f"a whole-manifest write ran between markers: {between}"
        )
        # The first write after the stabilization start already carries both
        # held guard events, in their recorded order.
        first_write = next(
            payload for name, _t, payload in timeline[stab:] if name == "MANIFEST_WRITE"
        )
        types = first_write["types"]
        last_guard = max(i for i, t in enumerate(types) if t == "filter_isolation_guard_completed")
        assert types[last_guard - 1] == "filter_isolation_guard_started"
        assert types[-1] == "inter_epoch_stabilization"
    # The last guard has no following stabilization; its events stay held
    # until the next whole-manifest write (the conductor's flush after the
    # interval loop, or stop()); the stop-path write puts them on disk.
    guard_types = {"filter_isolation_guard_started", "filter_isolation_guard_completed"}
    on_disk = json.loads((run_dir / "run_manifest.json").read_text())
    # 3 guards x 2 events in memory; the first two guards' 4 are on disk, the
    # last guard's 2 are still held.
    assert sum(e["type"] in guard_types for e in manager._manifest["events"]) == 6
    assert sum(e["type"] in guard_types for e in on_disk["events"]) == 4
    manager.flush_held_manifest_write()
    on_disk = json.loads((run_dir / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == [
        e["type"] for e in manager._manifest["events"]
    ]
    assert sum(e["type"] in guard_types for e in on_disk["events"]) == 6


@pytest.mark.asyncio
async def test_final_manifest_is_byte_identical_with_and_without_held_writes(tmp_path, monkeypatch):
    """Same event sequence, same clock: the final file and its sha256 are unchanged."""

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # wall-clock fields (e.g. read_completed_utc)
            return datetime(2026, 11, 9, tzinfo=timezone.utc)

    monkeypatch.setattr(run_manager_module, "_now", lambda: FIXED_NOW)
    monkeypatch.setattr(marker_tracker_module, "_now", lambda: FIXED_NOW)
    monkeypatch.setattr(conductor_module, "datetime", _FrozenDatetime)
    held_manager, _c, held_timeline, held_dir = await _run_sequence(
        tmp_path / "held", monkeypatch, write_cost=False
    )
    held_manager._write_manifest()  # the stop() write (run_manager.stop)

    # Baseline = the behaviour before the fix: every event rewrites the file.
    def immediate(self, event_type, payload=None):
        return ProtocolRunManager.record_manifest_event(self, event_type, payload)

    monkeypatch.setattr(ProtocolRunManager, "record_manifest_event_held", immediate)
    plain_manager, _c, plain_timeline, plain_dir = await _run_sequence(
        tmp_path / "plain", monkeypatch, write_cost=False
    )
    plain_manager._write_manifest()

    # The two runs differ in how often the file was rewritten (two fewer
    # rewrites per guard), not in what the final file holds.
    writes = [
        sum(1 for name, _t, _p in timeline if name == "MANIFEST_WRITE")
        for timeline in (held_timeline, plain_timeline)
    ]
    assert writes[0] == writes[1] - 2 * 3, writes
    held_bytes = (held_dir / "run_manifest.json").read_bytes()
    plain_bytes = (plain_dir / "run_manifest.json").read_bytes().replace(
        str(plain_dir).encode(), str(held_dir).encode()
    )
    first_diff = next(
        (i for i, (a, b) in enumerate(zip(held_bytes, plain_bytes)) if a != b), None
    )
    assert held_bytes == plain_bytes, (
        held_bytes[max(0, (first_diff or 0) - 300):(first_diff or 0) + 80],
        plain_bytes[max(0, (first_diff or 0) - 300):(first_diff or 0) + 80],
    )
    assert hashlib.sha256(held_bytes).hexdigest() == hashlib.sha256(plain_bytes).hexdigest()
    assert any(
        e["type"] == "filter_isolation_guard_completed"
        for e in json.loads(held_bytes)["events"]
    )


def _bare_manager(directory: Path) -> ProtocolRunManager:
    directory.mkdir(parents=True, exist_ok=True)
    manager = ProtocolRunManager(base_dir=directory)
    manager.active_run = SimpleNamespace(run_dir=directory)
    manager._manifest = {"run_id": "r", "events": []}
    return manager


def _count_writes(monkeypatch) -> list:
    real = run_manager_module.atomic_write_json
    calls: list = []
    monkeypatch.setattr(
        run_manager_module, "atomic_write_json",
        lambda path, value, *a, **k: (calls.append(path), real(path, value, *a, **k)),
    )
    return calls


def test_held_event_is_in_memory_at_once_and_on_disk_at_the_next_write(tmp_path, monkeypatch):
    monkeypatch.setattr(run_manager_module, "_now", lambda: FIXED_NOW)
    manager = _bare_manager(tmp_path)
    calls = _count_writes(monkeypatch)
    manager.record_manifest_event("before")
    assert len(calls) == 1
    entry = manager.record_manifest_event_held("held", {"x": 1})
    assert entry == {"type": "held", "local_time": FIXED_NOW, "lsl_timestamp": None,
                     "payload": {"x": 1}}
    assert len(calls) == 1  # no write
    assert [e["type"] for e in manager._manifest["events"]] == ["before", "held"]
    # Durable state until the next write: the previous complete file (atomic replace).
    on_disk = json.loads((tmp_path / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == ["before"]
    # Any ordinary write carries the held event and clears the hold.
    manager.record_manifest_event("after")
    assert len(calls) == 2
    on_disk = json.loads((tmp_path / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == ["before", "held", "after"]
    manager.flush_held_manifest_write()
    assert len(calls) == 2  # nothing held any more


def test_flush_writes_once_only_when_something_is_held(tmp_path, monkeypatch):
    manager = _bare_manager(tmp_path)
    calls = _count_writes(monkeypatch)
    manager.flush_held_manifest_write()
    assert calls == []
    manager.record_manifest_event_held("a")
    manager.record_manifest_event_held("b")
    manager.flush_held_manifest_write()
    manager.flush_held_manifest_write()
    assert len(calls) == 1
    on_disk = json.loads((tmp_path / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == ["a", "b"]


def test_held_event_inside_a_deferred_span_is_written_once_at_span_exit(tmp_path, monkeypatch):
    manager = _bare_manager(tmp_path)
    calls = _count_writes(monkeypatch)
    manager.record_manifest_event_held("held")
    with manager.deferred_manifest_write():
        manager.record_manifest_event("in_span")
        manager.flush_held_manifest_write()  # deferred by the span, not written now
        assert calls == []
    assert len(calls) == 1
    on_disk = json.loads((tmp_path / "run_manifest.json").read_text())
    assert [e["type"] for e in on_disk["events"]] == ["held", "in_span"]


def test_held_radio_link_recovery_is_merged_like_an_ordinary_event(tmp_path, monkeypatch):
    monkeypatch.setattr(run_manager_module, "_now", lambda: FIXED_NOW)
    payload = {"recovery": {"kind": "radio_link_recovery", "context": "stream",
                            "detected_at": "t0", "outcome": "recovered"}}
    held = _bare_manager(tmp_path / "held")
    plain = _bare_manager(tmp_path / "plain")
    held.record_manifest_event_held("radio", payload)
    plain.record_manifest_event("radio", payload)
    assert held._manifest["radio_link_recoveries"] == plain._manifest["radio_link_recoveries"]
    held.flush_held_manifest_write()
    assert (tmp_path / "held" / "run_manifest.json").read_bytes() == (
        tmp_path / "plain" / "run_manifest.json"
    ).read_bytes().replace(str(tmp_path / "plain").encode(), str(tmp_path / "held").encode())
