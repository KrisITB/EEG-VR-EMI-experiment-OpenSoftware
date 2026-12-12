"""P7b task 2 (T-260): one ordered writer thread for the in-Run manifest rewrites.

The conductor rewrites the whole ``raw/host_events/protocol_runtime.json`` 7-9
times per epoch; the write + fsync + atomic replace now runs on one writer
thread (``eeg.protocols.manifest_writer.OrderedManifestWriter``), the snapshot
(encode to bytes) still on the loop, in order. What these tests pin:

* the FINAL bytes and sha256 on disk are identical to the synchronous path for
  one script of updates (events, held events, deferred spans, a span that
  raises, a write failure), and every payload the writer wrote is one the
  synchronous path wrote, in the same order (nothing reordered; only
  not-yet-started payloads are coalesced, newest wins);
* the write runs off the loop thread and the loop is not held by it;
* a failed background write is logged at once and raised, as the same
  exception, at the next manifest write; start()/stop() and callers off the
  loop wait for their own write (errors raised to them, as before);
* Run stop: the writer is drained before raw/ is listed and hashed, so the
  inventoried sha256 of protocol_runtime.json is the sha256 of the bytes the
  synchronous path would have written from the same in-memory manifest.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.protocols.run_manager as run_manager_module
from eeg.acquisition.io import atomic_write_bytes, json_payload_bytes
from eeg.protocols.manifest_writer import THREAD_NAME, OrderedManifestWriter
from eeg.protocols.run_manager import ProtocolRunManager
from eeg.research_provenance import RUN_MANIFEST_SCHEMA

pytestmark = pytest.mark.tier1

FIXED_NOW = "2026-11-10T00:00:00+00:00"
RUNTIME = Path("raw") / "host_events" / "protocol_runtime.json"


def _manager(writer: OrderedManifestWriter | None) -> ProtocolRunManager:
    """A simple-manifest Run at the RELATIVE directory ``run`` (bytes comparable across dirs)."""

    run_dir = Path("run")
    (run_dir / "raw" / "host_events").mkdir(parents=True)
    (run_dir / "run_manifest.json").write_text(json.dumps({"schema_version": RUN_MANIFEST_SCHEMA}))
    manager = ProtocolRunManager(base_dir=Path("."), manifest_writer=writer)
    manager.active_run = SimpleNamespace(run_dir=run_dir, run_id="run_p7b")
    manager._manifest = {"run_id": "run_p7b", "events": [], "run_dir": str(run_dir)}
    return manager


def _script(manager: ProtocolRunManager, *, failing_event: str | None = None) -> list:
    """One fixed sequence of manifest updates; returns the exceptions raised, in order."""

    raised: list = []

    def guarded(fn, *args):
        try:
            fn(*args)
        except OSError as exc:
            raised.append(exc)

    big = {"samples": list(range(20_000))}  # a few hundred kB per rewrite
    manager.record_manifest_event("a", {"x": 1})
    manager.record_manifest_event_held("held_b", {"y": 2})
    with manager.deferred_manifest_write():
        manager.record_manifest_event("c")
        manager.record_manifest_event("d", big)
    with pytest.raises(RuntimeError):
        with manager.deferred_manifest_write():
            manager.record_manifest_event("e_before_error")
            raise RuntimeError("marker send failed")
    manager.record_quest_refresh_result({"refresh_revision": 1, "status": "ok"})
    for index in range(12):
        guarded(manager.record_manifest_event, f"burst_{index}", big)
        if failing_event and index == 3:
            # let the failing background write finish before the next call
            _wait_idle(manager.manifest_writer)
    manager.record_manifest_event_held("held_last", {"z": 3})
    manager.flush_held_manifest_write()
    guarded(manager.record_manifest_event, "after_failure_retry")
    return raised


def _wait_idle(writer: OrderedManifestWriter | None) -> None:
    deadline = time.monotonic() + 10
    while writer is not None and writer.pending() and time.monotonic() < deadline:
        time.sleep(0.005)


def _sync_reference(tmp_path, monkeypatch, *, fail_on: str | None = None) -> tuple[bytes, list, list]:
    """Run the script synchronously (no writer) on the loop thread; record every payload."""

    monkeypatch.chdir(tmp_path / "sync")
    payloads: list[bytes] = []
    real = run_manager_module.atomic_write_json
    failed = {"done": False}

    def recording(path, value, *args, **kwargs):
        if Path(path).name == "protocol_runtime.json":
            payload = json_payload_bytes(value)
            if fail_on and not failed["done"] and f'"{fail_on}"'.encode() in payload:
                failed["done"] = True
                raise OSError(28, "No space left on device (test)")
            payloads.append(payload)
        return real(path, value, *args, **kwargs)

    monkeypatch.setattr(run_manager_module, "atomic_write_json", recording)
    manager = _manager(None)

    async def drive():
        return _script(manager)

    raised = asyncio.run(drive())
    monkeypatch.setattr(run_manager_module, "atomic_write_json", real)
    return (Path("run") / RUNTIME).read_bytes(), payloads, raised


def _writer_run(tmp_path, monkeypatch, *, fail_on: str | None = None, write_delay_s: float = 0.0):
    monkeypatch.chdir(tmp_path / "writer")
    written: list[bytes] = []
    threads: set = set()
    failed = {"done": False}

    def write_bytes(path, payload):
        threads.add(threading.current_thread().name)
        if write_delay_s:
            time.sleep(write_delay_s)
        if fail_on and not failed["done"] and f'"{fail_on}"'.encode() in payload:
            failed["done"] = True
            raise OSError(28, "No space left on device (test)")
        written.append(bytes(payload))
        atomic_write_bytes(path, payload)

    writer = OrderedManifestWriter(write_bytes=write_bytes)
    manager = _manager(writer)

    async def drive():
        raised = _script(manager, failing_event=fail_on)
        return raised

    raised = asyncio.run(drive())
    manager.drain_manifest_writes()
    return (Path("run") / RUNTIME).read_bytes(), written, raised, threads, writer


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(run_manager_module, "_now", lambda: FIXED_NOW)
    (tmp_path / "sync").mkdir()
    (tmp_path / "writer").mkdir()
    return tmp_path


def _is_ordered_subsequence(part: list, whole: list) -> bool:
    iterator = iter(whole)
    return all(any(item == candidate for candidate in iterator) for item in part)


def test_final_bytes_and_sha256_are_identical_and_nothing_is_reordered(dirs, monkeypatch):
    sync_bytes, sync_payloads, sync_raised = _sync_reference(dirs, monkeypatch)
    writer_bytes, written, raised, threads, writer = _writer_run(dirs, monkeypatch, write_delay_s=0.02)
    assert sync_raised == [] and raised == []
    assert writer_bytes == sync_bytes
    assert hashlib.sha256(writer_bytes).hexdigest() == hashlib.sha256(sync_bytes).hexdigest()
    # Every written payload is a synchronous payload, in the same order; the last one is the last.
    assert written and written[-1] == sync_payloads[-1]
    assert _is_ordered_subsequence(written, sync_payloads)
    assert threads == {THREAD_NAME}, threads
    on_disk = json.loads(writer_bytes)
    assert [e["type"] for e in on_disk["events"]][-3:] == ["burst_11", "held_last", "after_failure_retry"]


def test_a_failed_background_write_is_logged_raised_at_the_next_main_path_write_and_recorded(dirs, monkeypatch, caplog):
    sync_bytes, _payloads, sync_raised = _sync_reference(dirs, monkeypatch, fail_on="burst_3")
    caplog.set_level(logging.ERROR, logger="eeg.protocols.manifest_writer")
    writer_bytes, _written, raised, _threads, _writer = _writer_run(dirs, monkeypatch, fail_on="burst_3")
    # Today: the failing call raises. Now: the Run's next main-path write raises the same error.
    assert len(sync_raised) == 1 and len(raised) == 1
    assert isinstance(raised[0], OSError) and raised[0].errno == 28
    assert any("Run manifest write failed on the writer thread" in r.getMessage() for r in caplog.records)
    # Fix round (eeg F1): the failure is recorded in the Run's manifest; apart from
    # that one warning entry the final file is identical to the synchronous one.
    on_disk = json.loads(writer_bytes)
    warnings = on_disk.pop("warnings")
    assert [(w["code"], w["errno"], w["error_type"]) for w in warnings] == [
        ("manifest_background_write_failed", 28, "OSError")]
    assert warnings[0]["failed_at"].endswith("+00:00") and "No space left" in warnings[0]["message"]
    assert json_payload_bytes(on_disk) == sync_bytes
    assert hashlib.sha256(json_payload_bytes(on_disk)).digest() == hashlib.sha256(sync_bytes).digest()


def test_the_write_runs_off_the_loop_and_does_not_hold_it(dirs, monkeypatch):
    monkeypatch.chdir(dirs / "writer")
    seen: dict = {}

    def slow_write(path, payload):
        seen["thread"] = threading.get_ident()
        time.sleep(0.6)  # stand-in for an fsync of a several-MB file under I/O load
        atomic_write_bytes(path, payload)

    manager = _manager(OrderedManifestWriter(write_bytes=slow_write))

    async def drive():
        loop_thread = threading.get_ident()
        t0 = time.perf_counter()
        manager.record_manifest_event("a", {"x": 1})
        call_s = time.perf_counter() - t0
        samples: list[float] = []
        for _ in range(20):
            s0 = time.perf_counter()
            await asyncio.sleep(0.01)
            samples.append(time.perf_counter() - s0 - 0.01)
        return loop_thread, call_s, max(samples)

    loop_thread, call_s, block = asyncio.run(drive())
    manager.drain_manifest_writes()
    assert seen["thread"] != loop_thread
    assert call_s < 0.25, call_s
    assert block < 0.25, block
    assert json.loads((Path("run") / RUNTIME).read_text())["events"][-1]["type"] == "a"


def test_off_loop_and_stop_writes_wait_for_their_own_write_and_raise_its_error(dirs, monkeypatch):
    monkeypatch.chdir(dirs / "writer")
    order: list[str] = []

    def write(path, payload):
        time.sleep(0.05)
        event = json.loads(payload)["events"][-1]["type"]
        if event == "fails":
            raise OSError(5, "I/O error (test)")
        order.append(event)
        atomic_write_bytes(path, payload)

    writer = OrderedManifestWriter(write_bytes=write)
    manager = _manager(writer)

    async def on_loop():
        manager.record_manifest_event("queued_on_loop")

    asyncio.run(on_loop())
    # Off the loop (no running loop on this thread): waits; the queued write lands first.
    manager.record_manifest_event("off_loop")
    assert order == ["queued_on_loop", "off_loop"]
    assert writer.pending() == 0
    with pytest.raises(OSError) as caught:
        manager.record_manifest_event("fails")
    assert caught.value.errno == 5
    manager.drain_manifest_writes()  # nothing kept: the waiting caller got it


def test_sync_mode_inside_start_and_stop_on_the_loop(dirs, monkeypatch):
    """start()/stop() are decorated: on the loop, their writes wait (errors raised there, as before)."""

    monkeypatch.chdir(dirs / "writer")
    calls: list[str] = []

    def write(path, payload):
        calls.append(threading.current_thread().name)
        atomic_write_bytes(path, payload)

    manager = _manager(OrderedManifestWriter(write_bytes=write))

    @run_manager_module._synchronous_manifest_writes
    def stop_like(self):
        self.record_manifest_event("inside_stop")
        return self.manifest_writer.pending()

    async def drive():
        return stop_like(manager)

    assert asyncio.run(drive()) == 0  # the write was already on disk when it returned
    assert calls == [THREAD_NAME]
    assert run_manager_module._sync_write_state(manager).depth == 0
    assert ProtocolRunManager.stop.__wrapped__ is not None
    assert ProtocolRunManager.start.__wrapped__ is not None


def test_sd_status_patch_keeps_its_place_after_queued_writes(dirs, monkeypatch):
    monkeypatch.chdir(dirs / "writer")

    def slow(path, payload):
        time.sleep(0.1)
        atomic_write_bytes(path, payload)

    manager = _manager(OrderedManifestWriter(write_bytes=slow))
    callback = manager._make_sd_status_callback(Path("run"))

    async def drive():
        manager.record_manifest_event("before_patch")
        callback({"status": "running"})

    asyncio.run(drive())
    manager.drain_manifest_writes()
    on_disk = json.loads((Path("run") / RUNTIME).read_text())
    # The patch was applied after the queued write, not overtaken by it.
    assert on_disk["events"][-1]["type"] == "before_patch"
    assert on_disk["sd_card"]["transfer"] == "running"


def test_without_a_writer_every_write_is_synchronous_as_before(dirs, monkeypatch):
    monkeypatch.chdir(dirs / "sync")
    manager = _manager(None)
    calls: list = []
    real = run_manager_module.atomic_write_json
    monkeypatch.setattr(
        run_manager_module, "atomic_write_json",
        lambda path, value, *a, **k: (calls.append(threading.get_ident()), real(path, value, *a, **k)),
    )

    async def drive():
        manager.record_manifest_event("a")
        return threading.get_ident()

    loop_thread = asyncio.run(drive())
    assert calls == [loop_thread]


def test_live_app_and_synthetic_runtime_use_the_writer():
    import inspect

    import main
    from eeg.testing import synthetic_runtime

    assert isinstance(main.state.protocols.manifest_writer, OrderedManifestWriter)
    assert "manifest_writer=OrderedManifestWriter()" in inspect.getsource(synthetic_runtime)


def test_writer_coalesces_only_not_started_tail_payloads_and_keeps_order(tmp_path):
    gate = threading.Event()
    written: list = []

    def write(path, payload):
        if payload == b"p1":
            gate.wait(10)
        written.append((Path(path).name, payload))

    writer = OrderedManifestWriter(write_bytes=write)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    writer.submit(a, b"p1")
    deadline = time.monotonic() + 5
    while writer.pending() != 1 or not writer._in_flight:  # p1 in flight
        assert time.monotonic() < deadline
        time.sleep(0.001)
    writer.submit(a, b"p2")
    writer.submit(a, b"p3")  # replaces p2: not started, same file, queue tail
    marks: list = []
    writer_call = threading.Thread(target=lambda: marks.append(writer.call(a, lambda: "rmw")))
    writer_call.start()
    while writer.pending() != 3:
        assert time.monotonic() < deadline
        time.sleep(0.001)
    writer.submit(a, b"p4")  # behind the read-modify-write: never moved ahead of it
    writer.submit(b, b"q1")
    writer.submit(a, b"p5")  # tail is b's payload: a new entry
    gate.set()
    writer_call.join(5)
    writer.drain()
    assert written == [("a.json", b"p1"), ("a.json", b"p3"), ("a.json", b"p4"),
                       ("b.json", b"q1"), ("a.json", b"p5")]
    assert marks == ["rmw"]
    assert writer.coalesced == 1 and writer.written == 5
    deadline = time.monotonic() + 5
    while writer._thread is not None:  # the thread exits when idle
        assert time.monotonic() < deadline
        time.sleep(0.001)
