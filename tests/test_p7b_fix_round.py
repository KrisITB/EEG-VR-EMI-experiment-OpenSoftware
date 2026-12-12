"""P7b fix round: a failed queued manifest write belongs to its RUN (eeg-review F1-F5,
software-review F2-F6). The reviewers' reproductions R1, R2, R4, R5 and probes 2/3:

* R1: after a queued write failed, a synchronous write (stop) does not raise the
  stale error and does write; the Run keeps the failure.
* R2: a best-effort site (synchronous) neither swallows nor clears it; the
  conductor's checkpoint raises it on the main path and the Run records it.
* R4: Run A's failure is never raised on Run B's first write.
* R5: ``call()`` (SD status patch) neither raises nor clears it.
* Software F3: a failed thread start queues nothing; the writer still works.
* Software F4 / EEG F5: a BaseException in a call() is handed to its waiter;
  nothing hangs; the writer still works.
* Software F5: the synchronous-write depth is per thread.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.protocols.run_manager as run_manager_module
from eeg.acquisition.io import atomic_write_bytes
from eeg.protocols.manifest_writer import OrderedManifestWriter
from eeg.protocols.run_manager import ProtocolRunManager
from eeg.research_provenance import RUN_MANIFEST_SCHEMA

pytestmark = pytest.mark.tier1

RUNTIME = Path("raw") / "host_events" / "protocol_runtime.json"


def _manager(root: Path, writer, name: str = "run") -> ProtocolRunManager:
    run_dir = root / name
    (run_dir / "raw" / "host_events").mkdir(parents=True)
    (run_dir / "run_manifest.json").write_text(json.dumps({"schema_version": RUN_MANIFEST_SCHEMA}))
    manager = ProtocolRunManager(base_dir=root, manifest_writer=writer)
    manager.active_run = SimpleNamespace(run_dir=run_dir, run_id=name)
    manager._manifest = {"run_id": name, "events": [], "run_dir": str(run_dir)}
    return manager


def _events(manager) -> list:
    path = Path(manager._manifest["run_dir"]) / RUNTIME
    return [e["type"] for e in json.loads(path.read_text())["events"]] if path.exists() else []


def _flaky(*tokens: str):
    done: set = set()

    def write(path, payload):
        time.sleep(0.01)
        for token in tokens:
            if token not in done and f'"{token}"'.encode() in payload:
                done.add(token)
                raise OSError(28, f"No space left on device (test {token})")
        atomic_write_bytes(path, payload)

    return write


def _idle(writer) -> None:
    deadline = time.monotonic() + 10
    while writer.pending():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_r1_a_synchronous_write_after_a_failed_queued_write_writes_and_does_not_raise(tmp_path):
    writer = OrderedManifestWriter(write_bytes=_flaky("master_sequence_complete"))
    manager = _manager(tmp_path, writer)

    async def drive():
        manager.record_manifest_event("epoch_1_end")
        manager.record_manifest_event("master_sequence_complete")  # fails on the writer thread
        _idle(writer)
        with manager.synchronous_manifest_writes():  # what stop() does
            manager.record_manifest_event("stop_write")

    asyncio.run(drive())
    assert _events(manager) == ["epoch_1_end", "master_sequence_complete", "stop_write"]
    path = Path(manager._manifest["run_dir"]) / RUNTIME
    assert writer.failure(path) is not None  # still kept for the Run (not consumed)
    with pytest.raises(OSError) as caught:
        manager.raise_background_manifest_write_failure()
    assert caught.value.errno == 28
    assert writer.failure(path) is None
    assert [w["code"] for w in manager._manifest["warnings"]] == ["manifest_background_write_failed"]


def test_r2_a_best_effort_site_neither_swallows_nor_clears_it_and_the_checkpoint_raises(tmp_path):
    from eeg.protocol_execution.conductor import ProtocolConductor

    writer = OrderedManifestWriter(write_bytes=_flaky("important_event"))
    manager = _manager(tmp_path, writer)
    conductor = ProtocolConductor.__new__(ProtocolConductor)
    conductor.protocol_manager = manager

    async def drive():
        manager.record_manifest_event("important_event")  # fails in the background
        _idle(writer)
        conductor._record_event_best_effort("physical_main_sd_close", {"ok": True})  # no raise
        with pytest.raises(OSError) as caught:
            conductor._raise_background_manifest_write_failure()
        return caught.value

    error = asyncio.run(drive())
    assert error.errno == 28 and "important_event" in str(error)
    # the best-effort record itself was written (synchronously) and carries everything
    assert _events(manager) == ["important_event", "physical_main_sd_close"]
    warning = manager._manifest["warnings"][0]
    assert warning["code"] == "manifest_background_write_failed" and warning["errno"] == 28
    assert manager._run_manifest_write_failure.error is error


def test_r2b_the_runs_next_main_path_write_raises_it_and_records_it(tmp_path):
    writer = OrderedManifestWriter(write_bytes=_flaky("e1"))
    manager = _manager(tmp_path, writer)

    async def drive():
        manager.record_manifest_event("e1")
        _idle(writer)
        with pytest.raises(OSError):
            manager.record_manifest_event("e2")  # main path: raised here, Run keeps it
        with pytest.raises(OSError):
            manager.raise_background_manifest_write_failure()  # still the Run's failure

    asyncio.run(drive())
    assert len(manager._manifest["warnings"]) == 1  # recorded once


def test_r4_run_a_failure_is_never_raised_on_run_b(tmp_path):
    writer = OrderedManifestWriter(write_bytes=_flaky("a_fail"))
    run_a = _manager(tmp_path, writer, "runA")
    run_b = _manager(tmp_path, writer, "runB")

    async def drive():
        run_a.record_manifest_event("a_fail")
        _idle(writer)
        run_b.record_manifest_event("b_first")  # no raise
        _idle(writer)
        with pytest.raises(OSError):
            run_a.record_manifest_event("a_next")

    asyncio.run(drive())
    assert _events(run_b) == ["b_first"]
    assert "warnings" not in run_b._manifest


def test_r5_call_neither_raises_nor_clears_a_kept_failure(tmp_path):
    writer = OrderedManifestWriter(write_bytes=_flaky("x_fail"))
    manager = _manager(tmp_path, writer)
    path = Path(manager._manifest["run_dir"]) / RUNTIME

    async def drive():
        manager.record_manifest_event("x_fail")
        _idle(writer)
        manager._make_sd_status_callback(Path(manager._manifest["run_dir"]))({"status": "running"})

    asyncio.run(drive())
    writer.drain()  # never raises
    assert writer.failure(path) is not None


def test_f3_a_failed_thread_start_queues_nothing_and_the_writer_still_works(tmp_path, monkeypatch):
    written: list = []
    writer = OrderedManifestWriter(write_bytes=lambda p, b: written.append(b))
    real_start = threading.Thread.start
    calls = {"n": 0}

    def failing_start(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("can't start new thread (test)")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", failing_start)
    with pytest.raises(RuntimeError):
        writer.submit(tmp_path / "x.json", b"1")
    assert writer.pending() == 0 and writer._thread is None
    writer.submit(tmp_path / "x.json", b"2")
    finished = threading.Event()
    threading.Thread(target=lambda: (writer.drain(), finished.set()), daemon=True).start()
    assert finished.wait(5), "drain hung after a failed thread start"
    assert written == [b"2"]


def test_f4_a_base_exception_in_a_call_reaches_its_waiter_and_nothing_hangs(tmp_path):
    written: list = []
    writer = OrderedManifestWriter(write_bytes=lambda p, b: written.append(b))
    outcome: dict = {}

    def die():
        raise SystemExit("fn ended (test)")

    def waiter():
        try:
            writer.call(tmp_path / "y.json", die)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), "call() waiter hung after a BaseException"
    assert isinstance(outcome["error"], SystemExit)
    assert writer.pending() == 0
    writer.write(tmp_path / "y.json", b"after")  # the writer still works
    assert written == [b"after"]


def test_f5_the_synchronous_write_depth_is_per_thread(tmp_path):
    writer = OrderedManifestWriter(write_bytes=lambda p, b: atomic_write_bytes(p, b))
    manager = _manager(tmp_path, writer)
    seen: dict = {}
    inside = threading.Event()
    release = threading.Event()

    def other_thread():
        with manager.synchronous_manifest_writes():
            inside.set()
            release.wait(5)

    thread = threading.Thread(target=other_thread)
    thread.start()
    assert inside.wait(5)
    try:
        seen["here"] = getattr(run_manager_module._sync_write_state(manager), "depth", 0)
    finally:
        release.set()
        thread.join(5)
    assert seen["here"] == 0


def test_a_run_failure_record_never_reaches_the_next_run(tmp_path):
    """eeg-review (fix round 3): start() clears the record where it commits to the new
    Run (a marked block inside start(), after the refusal checks)."""

    # 1. Run A half-stopped (its stop() raised after setting status): NOT recording.
    #    P7c (T-281): a new start() is now REFUSED (never silently replaces it) and
    #    Run A keeps its record for the Stop that finalises it.
    from eeg.protocols.run_manager import RunStopIncompleteError

    manager = ProtocolRunManager(base_dir=tmp_path / "data")
    manager._run_manifest_write_failure = "RUN A failure"
    manager.active_run = SimpleNamespace(run_dir=tmp_path / "runA", run_id="runA", status="aborted")
    with pytest.raises(RunStopIncompleteError):
        manager.start("aliasing_nyquist_proof", board_manager=SimpleNamespace(source_mode="emulator"))
    assert manager._run_manifest_write_failure == "RUN A failure"
    #    Once Run A is finalised (no active Run), Run B's start() clears the record
    #    where it commits to the new Run.
    manager.active_run = None
    reached: dict = {}
    real_writer = run_manager_module.ContinuousRunWriter

    class StopAfterCommit(real_writer):
        def open(self):  # the line after this is where start() commits to the new Run
            super().open()
            reached["record_at_open"] = manager._run_manifest_write_failure

    run_manager_module.ContinuousRunWriter = StopAfterCommit
    try:
        try:
            manager.start("aliasing_nyquist_proof", board_manager=SimpleNamespace(source_mode="emulator"))
        except Exception:  # noqa: BLE001 -- only the reset point matters here
            pass
    finally:
        run_manager_module.ContinuousRunWriter = real_writer
    assert "record_at_open" in reached, "start() never reached the point where it commits to the new Run"
    assert manager._run_manifest_write_failure is None, "Run A's record survived into Run B's start()"

    # 2. A start() refused during a RECORDING Run keeps that Run's record.
    manager = ProtocolRunManager(base_dir=tmp_path / "data2")
    manager._run_manifest_write_failure = "recording run failure"
    manager.active_run = SimpleNamespace(run_dir=tmp_path / "runR", run_id="runR", status="recording")
    with pytest.raises(Exception):
        manager.start("aliasing_nyquist_proof", board_manager=SimpleNamespace(source_mode="emulator"))
    assert manager._run_manifest_write_failure == "recording run failure"


def test_stop_drains_before_any_state_change():
    import inspect

    stop_source = inspect.getsource(ProtocolRunManager.stop)
    assert stop_source.index("self.drain_manifest_writes()") < stop_source.index("_stop_run(")


def test_the_failure_is_raised_once_and_later_writes_write_as_before(tmp_path):
    """After the one raise on the main path the abort handler's writes work as before."""

    writer = OrderedManifestWriter(write_bytes=_flaky("e1"))
    manager = _manager(tmp_path, writer)

    async def drive():
        manager.record_manifest_event("e1")
        _idle(writer)
        with pytest.raises(OSError):
            manager.record_manifest_event("e2")
        manager.record_manifest_event("abort_handler_event")  # no raise: written

    asyncio.run(drive())
    writer.drain()
    assert _events(manager) == ["e1", "e2", "abort_handler_event"]
    assert manager._run_manifest_write_failure is not None  # kept for stop()
