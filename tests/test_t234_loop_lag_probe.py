"""T-234 task 2: the log-only event-loop lag probe.

A small asyncio task, started with the live server, that logs a WARNING when
the loop lags by 0.5 s or more, naming the asyncio tasks present at the time
(with each one's top coroutine frame).  It is a diagnostic only: it writes
nothing but log records -- no run record, no manifest, no file.
Fakes only; no hardware, no port 8000.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import os
import time
from pathlib import Path

import pytest

from eeg.app_runtime.loop_lag_probe import DEFAULT_LAG_WARN_S, DEFAULT_TICK_S, LoopLagProbe

pytestmark = pytest.mark.tier1

MODULE_PATH = Path(__file__).resolve().parents[1] / "eeg" / "app_runtime" / "loop_lag_probe.py"


def test_defaults_are_a_100ms_tick_and_a_half_second_warning_bound():
    assert DEFAULT_TICK_S == pytest.approx(0.1)
    assert DEFAULT_LAG_WARN_S == pytest.approx(0.5)


def test_a_blocking_call_logs_one_warning_naming_the_tasks(caplog, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def body():
        probe = LoopLagProbe()
        probe.start()
        await asyncio.sleep(0.25)  # let it tick

        async def idle_waiter():
            await asyncio.sleep(30)

        async def blocking_culprit():
            time.sleep(0.8)  # a synchronous call on the loop, like an on-loop native read
            await asyncio.sleep(30)

        waiter = asyncio.create_task(idle_waiter(), name="t234-idle-waiter")
        culprit = asyncio.create_task(blocking_culprit(), name="t234-blocking-culprit")
        await asyncio.sleep(0.4)
        await probe.stop()
        for task in (waiter, culprit):
            task.cancel()
        await asyncio.gather(waiter, culprit, return_exceptions=True)
        return probe

    with caplog.at_level(logging.WARNING, logger="eeg-vr-emi"):
        probe = asyncio.run(body())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Event loop lag" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    message = warnings[0].getMessage()
    assert "t234-idle-waiter" in message and "t234-blocking-culprit" in message
    assert "idle_waiter" in message or "blocking_culprit" in message  # top coroutine frame
    assert probe.max_lag_s >= 0.5
    assert probe.warning_count == 1
    assert list(tmp_path.iterdir()) == [], "the probe writes no file"


def test_no_warning_without_lag(caplog):
    async def body():
        probe = LoopLagProbe()
        probe.start()
        await asyncio.sleep(0.5)
        await probe.stop()
        return probe

    with caplog.at_level(logging.WARNING, logger="eeg-vr-emi"):
        probe = asyncio.run(body())
    assert "Event loop lag" not in caplog.text
    assert probe.warning_count == 0


def test_stop_is_safe_twice_and_before_start_and_on_a_closed_loop():
    async def body():
        probe = LoopLagProbe()
        await probe.stop()  # never started
        probe.start()
        probe.start()  # idempotent
        await asyncio.sleep(0.15)
        await probe.stop()
        await probe.stop()
        assert probe.running is False

    asyncio.run(body())


def test_stop_from_another_loop_leaves_the_owning_loops_probe_alone():
    """T-253: two app lifespans on two loops share the one global probe.

    The probe starts on loop A; loop B's start() is a no-op and B's stop() must
    not await (or orphan) A's task -- only A's own stop() ends it.
    """
    import threading

    probe = LoopLagProbe()
    loop_a = asyncio.new_event_loop()
    thread_a = threading.Thread(target=loop_a.run_forever, daemon=True)
    thread_a.start()
    try:
        asyncio.run_coroutine_threadsafe(_start(probe), loop_a).result(timeout=5)
        assert probe.running is True

        async def other_loop_lifespan():
            probe.start()  # already running on A: no-op
            await asyncio.sleep(0.15)
            await probe.stop()  # B's lifespan end: must not raise, must not stop A's probe

        asyncio.run(other_loop_lifespan())
        assert probe.running is True, "loop B's stop() must leave loop A's probe running"

        asyncio.run_coroutine_threadsafe(probe.stop(), loop_a).result(timeout=5)
        assert probe.running is False
    finally:
        loop_a.call_soon_threadsafe(loop_a.stop)
        thread_a.join(timeout=5)
        loop_a.close()


def test_start_on_a_new_loop_after_the_owning_loop_closed_without_stop():
    """A probe whose loop has gone away (never stopped) is replaced, not kept as 'running'."""

    probe = LoopLagProbe()
    dead = asyncio.new_event_loop()
    dead.run_until_complete(_start(probe))
    dead.close()  # task left pending on a closed loop

    async def body():
        probe.start()
        await asyncio.sleep(0.15)
        assert probe.running is True
        assert probe._task.get_loop() is asyncio.get_running_loop()
        await probe.stop()
        assert probe.running is False

    asyncio.run(body())


async def _start(probe: LoopLagProbe) -> None:
    probe.start()


def test_probe_is_log_only_it_imports_no_recording_or_manifest_code():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {
        "__future__", "asyncio", "logging", "sys", "threading", "time", "traceback", "typing",
        "eeg.app_runtime.shared",
    }, imported
    source = MODULE_PATH.read_text(encoding="utf-8")
    for forbidden in ("open(", "write_text", "write_bytes", "manifest", "json.dump"):
        assert forbidden not in source, forbidden


def test_live_lifespan_starts_the_probe_and_stops_it_at_shutdown(monkeypatch):
    import main

    seen: dict = {}

    async def fake_shutdown():
        seen["running_at_shutdown"] = main.LOOP_LAG_PROBE.running
        return {}

    monkeypatch.setattr(main.state, "shutdown", fake_shutdown)
    monkeypatch.setattr(main.state.quest.preparation, "downgrade_leftover", lambda: None)
    monkeypatch.setattr(main.state, "owns_headset", False, raising=False)  # restored after the test

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            seen["running_in_lifespan"] = main.LOOP_LAG_PROBE.running

    asyncio.run(run())
    assert seen["running_in_lifespan"] is True
    assert seen["running_at_shutdown"] is True  # still watching the shutdown itself
    assert main.LOOP_LAG_PROBE.running is False
