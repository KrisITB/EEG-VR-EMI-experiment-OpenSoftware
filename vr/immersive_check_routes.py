"""Headset-check helpers shared by the Pre-run route.

The separate Pre-run "Headset immersive check" and its routes
(``GET``/``POST /api/pre-run/headset-immersive-check``) are removed: that check is folded into the run
(:func:`vr.refresh_response_check.run_headset_response_check_in_immersive`).
What stays here is what the route and Arm use: the headset serial and
source helpers, the single-run lock, the run-active refusal
(:func:`headset_run_active_reason`), the page-level exit sender
(:func:`make_send_exit`) and :func:`run_holding_lock`.
"""

from __future__ import annotations

import asyncio
import json
import threading


def _headset_serial(state) -> str | None:
    serial = None
    try:
        serial = state.vr_device.state.hardware_identifier
    except AttributeError:
        serial = None
    if not serial:
        try:
            if state.quest.is_emulator_enabled is True:
                serial = state.quest.emulator.serial
        except AttributeError:
            serial = None
    return serial if isinstance(serial, str) and serial else None


def _source(state) -> str:
    # One determination, shared with the record writer.
    from vr.refresh_response_check import source_of_state

    return source_of_state(state)


#: Public names: Arm (``eeg/routes_arm.py``) resolves the headset serial and
#: source with the SAME helpers the Pre-run check route records under.
headset_serial_of = _headset_serial
source_of = _source


class HeadsetCheckLocks:
    """The lock a Pre-run headset check holds while it drives the headset.
    Kept as a small class so the route and its tests share one name."""

    def __init__(self) -> None:
        self.response = threading.Lock()


def headset_run_active_reason(state) -> str | None:
    """Why a Pre-run headset check must not drive the headset now (a
    protocol run, a campaign, or a running sandbox session), or ``None``."""
    from eeg.routes_sandbox import sandbox_end_blocked_reason

    active_reason = sandbox_end_blocked_reason(state)
    sessions = getattr(state, "sessions", None)
    sandbox = getattr(sessions, "active_session", None)
    if active_reason is None and sandbox is not None and getattr(sandbox, "status", "running") == "running":
        active_reason = "a sandbox session is running"
    return active_reason


def make_send_exit(state, loop):
    """``send_exit(page_id) -> clients reached``: delivers the page-level
    ``exit_immersive`` ``vr_cmd`` to the check page's own WebSocket session
    (no sandbox session, no EEG marker). Called from a worker thread."""
    ws_mgr = getattr(state, "ws_mgr", None)

    def send_exit(page_id: str) -> int:
        if ws_mgr is None:
            return 0
        message = json.dumps({"type": "vr_cmd", "session_id": page_id, "action": "exit_immersive"})
        future = asyncio.run_coroutine_threadsafe(ws_mgr.send_session(page_id, message, role="vr"), loop)
        return int(future.result(timeout=10))

    return send_exit


async def run_holding_lock(lock: threading.Lock, fn, *args, **kwargs):
    """Run ``fn`` in a worker thread while ``lock`` (already acquired by the
    caller) stays held, and release it exactly once (review)

    * by the WORKER, when ``fn`` returns or raises -- so a request handler
      that is cancelled (client gone, server shutting down) can never free
      the lock while the worker is still driving the headset;
    * by the handler only if it is cancelled before the worker ever started
      (then ``fn`` is guaranteed never to run).
    """
    guard = threading.Lock()
    status = {"started": False, "abandoned": False}

    def worker():
        with guard:
            if status["abandoned"]:
                return None  # the handler gave up first and released the lock
            status["started"] = True
        try:
            return fn(*args, **kwargs)
        finally:
            lock.release()

    try:
        return await asyncio.to_thread(worker)
    except BaseException:
        with guard:
            if not status["started"]:
                status["abandoned"] = True
                lock.release()
        raise
