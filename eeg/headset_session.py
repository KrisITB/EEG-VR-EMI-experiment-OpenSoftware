"""the thin seam between the routes and ``quest.preparation``.

The headset is prepared once at operator Connect (``vr.quest_preparation``) and
restored on every exit path: Disconnect, campaign/collection end, stop, abort,
disarm, failure and server shutdown. NOTHING restores between Runs, and Arm /
Resume only *verify*. Every helper here is fail-soft: a headset problem is
returned as a visible dict, never raised into an abort or a shutdown.
Software commands over USB only.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

RESTORE_KEY = "headset_restore"
RECORD_KEY = "headset_preparation"


def _preparation(quest: Any):
    try:
        return getattr(quest, "preparation", None) if quest is not None else None
    except Exception:  # noqa: BLE001 -- a broken Quest service must not break an exit path
        return None


def restore_headset(quest: Any, reason: str, *, always: bool = False) -> dict:
    """Restore the headset if (and only if) it was prepared. Never raises.

    ``ok`` False means the headset could NOT be restored (the marker is kept so
    the next Connect retries). ``skipped`` True means nothing was prepared."""
    prep = _preparation(quest)
    if prep is None:
        return {"ok": True, "skipped": True, "reason": reason, "message": "No headset service; nothing to restore."}
    try:
        outcome = prep.restore(reason) if always else prep.restore_if_prepared(reason)
        result = outcome.to_dict()
        if result.get("ok") and not result.get("skipped"):
            # The session this page needle pointed at is over.
            try:
                quest._immersive_needle = None
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("[headset-session] restore failed (%s): %s", reason, exc, exc_info=True)
        result = {"ok": False, "ready": False, "skipped": False, "reason": reason,
                  "message": f"headset not restored: unexpected error ({type(exc).__name__}: {exc})"}
    logger.info("[headset-session] restore (%s): %s", reason, result.get("message"))
    try:
        quest.last_headset_restore = result
    except Exception:  # noqa: BLE001 -- recording is best-effort
        pass
    return result


def restore_headset_always(quest: Any, reason: str) -> dict:
    """Operator Disconnect: always write the declared normal values."""
    return restore_headset(quest, reason, always=True)


def headset_state_body(prepared: bool, message: str, **extra) -> dict:
    """The one Connect / Disconnect / headset-state answer shape.
    Green (``connected``/``prepared``) only when the marker status is "prepared"."""
    return {"connected": prepared, "prepared": prepared, "message": message, **extra}


def headset_marker_state(quest: Any) -> dict:
    """Marker-only headset state for the side panel (NO ADB traffic). Never raises.

    ``prepared``: the last Connect completed its full read-back; ``restorable``:
    a marker exists (Disconnect can still put the settings back);
    ``last_restore``: the newest restore result (campaign end, stop, failure,
    Disconnect, ...), or None."""
    prep = _preparation(quest)
    prepared = restorable = False
    if prep is not None:
        try:
            prepared = bool(prep.is_connected())
            restorable = bool(prep.is_prepared())
        except Exception:  # noqa: BLE001 -- a display read must not break the device state
            prepared = restorable = False
    last = getattr(quest, "last_headset_restore", None) if quest is not None else None
    return {"prepared": prepared, "restorable": restorable,
            "last_restore": dict(last) if isinstance(last, dict) else None}


async def change_headset_connection(state: Any, action: str, *, reason: str = "disconnect") -> dict:
    """Connect / Disconnect headset: THE one function behind the side-panel
    VR switch (Real -> connect; Off / Emulator -> disconnect first), the
    flight-deck Connect / Disconnect headset buttons and Pre-run "Connect both
    devices" (which goes through the side-panel switch).

    ``connect`` prepares the headset (wake, stay-on, proximity override,
    Guardian paused) and reads every value back; ``disconnect`` writes the
    declared normal values and reads them back (always, like the flight-deck
    Disconnect). A headset already prepared is woken and verified only
    (``already_prepared`` True, no setting written). Refused (``refused`` True)
    while a Run is actually live (:func:`headset_busy_reason`) or for an
    unknown action. Never raises; the answer is the :func:`headset_state_body`
    shape plus ``action``."""
    import asyncio

    quest = getattr(state, "quest", None)
    prep = _preparation(quest)
    if action not in ("connect", "disconnect"):
        return headset_state_body(False, f"unknown headset action {action!r}; nothing was sent",
                                  action=action, refused=True)
    if busy := headset_busy_reason(state):
        connected = bool(prep.is_connected()) if prep is not None else False
        restorable = bool(prep.is_prepared()) if prep is not None else False
        return headset_state_body(connected, busy, action=action, refused=True, restorable=restorable)
    if action == "connect":
        if prep is None:
            return headset_state_body(False, "headset not prepared: no headset service", action=action,
                                      failed_setting="headset", refused=False)
        # a headset already prepared (marker "prepared") is only
        # woken (the same wake Connect sends) and VERIFIED -- never restored and
        # re-applied, which would unpause Guardian. Only a failed verify
        # (drifted setting, tracking dialog, different headset) runs the full prepare.
        if prep.is_connected():
            verdict = await asyncio.to_thread(prep.wake_and_verify)
            if verdict.ready:
                return headset_state_body(
                    True, "headset already prepared; verified, nothing re-applied", action=action,
                    already_prepared=True, failed_setting=None, detail=None,
                    headset_preparation=verdict.to_dict(),
                )
        # (d) the connect-time browser force-stop asks
        # live, at the moment it would be sent, whether a Run is recording
        # (the busy check above is seconds earlier and does not read the SD
        # session); recording or cannot tell -> the force-stop is skipped.
        from vr.quest_control import run_recording_in_progress

        result = await asyncio.to_thread(
            prep.prepare, browser_reset_allowed=lambda: not run_recording_in_progress(state))
        return headset_state_body(
            result.ok, result.message, action=action, failed_setting=result.failed_setting,
            detail=result.detail, headset_preparation=result.to_dict(),
        )
    result = await asyncio.to_thread(restore_headset_always, quest, reason)
    # One truth with GET /api/quest/headset_state: connected = marker status
    # "prepared". A failed restore downgrades the marker, so connected is false,
    # but ``restorable`` stays true: press Disconnect again to retry.
    connected = bool(prep.is_connected()) if prep is not None else False
    restorable = bool(prep.is_prepared()) if prep is not None else False
    return headset_state_body(
        connected, result.get("message", ""), action=action,
        restored=bool(result.get("ok")), restorable=restorable, headset_restore=result,
    )


def attach_headset_restore(body: Any, restore: dict) -> Any:
    """Return ``body`` with the restore result under ``headset_restore`` (dict bodies only)."""
    if isinstance(body, dict):
        return {**body, RESTORE_KEY: restore}
    return body


def verify_headset(quest: Any):
    """``PreparationResult`` of ``quest.preparation.verify``; None when there is no Quest service."""
    prep = _preparation(quest)
    if prep is None:
        return None
    return prep.verify()


def wake_and_verify_headset(quest: Any):
    """``PreparationResult`` of ``quest.preparation.wake_and_verify`` (the
    between-Runs wake plus the same verify a Run start uses); None without a Quest service."""
    prep = _preparation(quest)
    if prep is None:
        return None
    return prep.wake_and_verify()


def headset_record_block(quest: Any) -> dict | None:
    """The additive ``headset_preparation`` record block, or None without a Quest service. Never raises."""
    prep = _preparation(quest)
    if prep is None:
        return None
    try:
        return prep.record_block()
    except Exception as exc:  # noqa: BLE001
        return {"prepared": None, "error": f"{type(exc).__name__}: {exc}"}


#: Per-call bound of the one build read (the headset health capture's 5 s,
#: never the ADB runner's 30 s default).
BUILD_FINGERPRINT_TIMEOUT_S = 5.0


def _runner_accepts_timeout(runner: Any) -> bool:
    try:
        params = inspect.signature(runner.run).parameters
    except (TypeError, ValueError, AttributeError):
        return False
    return "timeout_s" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def headset_build_fingerprint(quest: Any, *, timeout_s: float = BUILD_FINGERPRINT_TIMEOUT_S) -> str | None:
    """``ro.build.fingerprint`` of the authorised headset, or None. Never raises.

    ONE read-only ``adb shell getprop ro.build.fingerprint`` (F2, eeg-review of
    PR #745) -- never ``record_block()``, whose ~15 commands include
    ``rm -f /sdcard/window.xml`` and ``uiautomator dump``. The command is the
    one ``vr.quest_preparation.QuestPreparation._read_build_fingerprint`` sends
    (a test pins that they agree); it is sent here with ``timeout_s`` because
    that helper uses the runner's 30 s default. The serial is the preparation
    service's own authorised device (``_serial``: a host-side ``adb devices``,
    nothing sent to the headset)."""

    prep = _preparation(quest)
    if prep is None:
        return None
    try:
        serial = prep._serial()
        runner = getattr(quest, "_runner", None)
        if runner is not None and _runner_accepts_timeout(runner):
            result = runner.run(["adb", "-s", serial, "shell", "getprop", "ro.build.fingerprint"],
                                timeout_s=timeout_s)
            text = (getattr(result, "stdout", "") or "").strip()
        else:
            text = (prep._read_build_fingerprint(serial) or "").strip()
    except Exception:  # noqa: BLE001 -- an unreadable build is None, never a raise
        logger.info("[headset-session] build fingerprint unreadable", exc_info=True)
        return None
    return text or None


def headset_browser_version(quest: Any, *, timeout_s: float = BUILD_FINGERPRINT_TIMEOUT_S) -> str | None:
    """``versionName`` of ``com.oculus.browser`` on the authorised headset, or
    None. Never raises (pm137 (A), review F4).

    ONE read-only ``adb shell dumpsys package com.oculus.browser`` with
    ``timeout_s`` (the same read ``QuestPreparation._read_package_versions``
    makes for its own packages), never ``record_block()``."""

    import re

    from vr.quest_preparation import BROWSER_PACKAGE

    prep = _preparation(quest)
    if prep is None:
        return None
    try:
        serial = prep._serial()
        runner = getattr(quest, "_runner", None)
        if runner is not None and _runner_accepts_timeout(runner):
            result = runner.run(["adb", "-s", serial, "shell", "dumpsys", "package", BROWSER_PACKAGE],
                                timeout_s=timeout_s)
            text = getattr(result, "stdout", "") or ""
        else:
            text = prep._shell(serial, "dumpsys", "package", BROWSER_PACKAGE) or ""
    except Exception:  # noqa: BLE001 -- an unreadable version is None, never a raise
        logger.info("[headset-session] browser version unreadable", exc_info=True)
        return None
    match = re.search(r"versionName=(\S+)", text)
    return match.group(1) if match else None


def headset_identity_snapshot(state: Any) -> dict:
    """The Run manifest's ``devices.headset`` block (M1 item 4):
    ``{quest_serial, quest_build, quest_browser_version, source}``. The serial is
    the live VR device's hardware identifier, the build is
    ``ro.build.fingerprint`` read with ONE bounded getprop
    (:func:`headset_build_fingerprint`), the browser version ONE bounded
    ``dumpsys package`` (:func:`headset_browser_version`), and ``source`` is
    ``hardware``/``emulator`` (None when no headset is selected). A value that
    cannot be read is None. Never raises."""

    def _text(value: Any) -> str | None:
        return value if isinstance(value, str) and value.strip() else None

    vr_state = getattr(getattr(state, "vr_device", None), "state", None)
    source = getattr(getattr(vr_state, "active_source", None), "value", getattr(vr_state, "active_source", None))
    source = str(source).strip().lower() if isinstance(source, str) else None
    serial = _text(getattr(vr_state, "hardware_identifier", None))
    build = browser = None
    if serial is not None:
        build = _text(headset_build_fingerprint(getattr(state, "quest", None)))
        browser = _text(headset_browser_version(getattr(state, "quest", None)))
    return {
        "quest_serial": serial,
        "quest_build": build,
        "quest_browser_version": browser,
        "source": source if source in {"hardware", "emulator"} else None,
    }


def record_run_headset_preparation(state: Any) -> None:
    """Append the ``headset_preparation`` block to the Run's manifest events
    (additive; no gate). Never raises."""
    try:
        block = headset_record_block(getattr(state, "quest", None))
        if block is not None:
            state.protocols.record_manifest_event(RECORD_KEY, block)
    except Exception:  # noqa: BLE001
        logger.warning("[headset-session] could not record headset_preparation on the Run", exc_info=True)


GATED_PURPOSES = ("main", "hardware_system_test")


def headset_gate_in_scope(state: Any, purpose: Any = None) -> bool:
    """Is the headset-prepared gate in force? Same scope rule as Arm: Main or
    hardware system test, or a real (hardware) VR source. Emulator / synthetic
    rehearsal is not gated."""
    if getattr(state, "quest", None) is None:
        return False
    name = str(getattr(purpose, "value", purpose) or "").lower()
    if name in GATED_PURPOSES or name == "main_experiment":
        return True
    try:
        return state.vr_device.state.active_source.value == "hardware"
    except Exception:  # noqa: BLE001
        return False


def headset_gate_reason(state: Any, purpose: Any = None) -> str | None:
    """Plain refusal reason when the gate is in scope and the headset is not
    prepared (verify only: never applies, never restores), else None."""
    if not headset_gate_in_scope(state, purpose):
        return None
    verdict = verify_headset(state.quest)
    if verdict is None or verdict.ready:
        return None
    return f"{verdict.message}. Press Connect both devices (Preparation step 2)."


def headset_unprepared_marker_reason(state: Any) -> str | None:
    """Pre-run step 2 (cheap, marker only, no ADB traffic): a REAL headset that
    was found but whose Connect has not completed its full read-back. None when
    the gate is out of scope (emulator / no Quest) or the headset is prepared."""
    if not headset_gate_in_scope(state, None):
        return None
    prep = _preparation(state.quest)
    if prep is None:
        return None
    try:
        if prep.is_connected():
            return None
    except Exception:  # noqa: BLE001
        pass
    return "Headset found but not prepared. Press Connect both devices (Preparation step 2)."


def headset_busy_reason(state: Any) -> str | None:
    """Why Connect / Disconnect must not touch the headset now: a Run is actually
    LIVE (protocol run, conductor, campaign task, Main collection loop, running
    sandbox session). A PAUSED campaign / Main collection is not busy -- after a
    failure/stop/abort restore the operator must be able to Connect and Resume."""
    reason = None
    try:
        if getattr(getattr(state, "protocols", None), "active_run", None) is not None:
            reason = "a protocol run is active"
        elif getattr(state, "protocol_conductor", None) is not None and state.protocol_conductor.is_running():
            reason = "a protocol run is active"
        else:
            live_fn = getattr(state, "campaign_run_live", None)
            if callable(live_fn) and live_fn():
                reason = "a campaign or Main collection is running"
            else:
                sandbox = getattr(getattr(state, "sessions", None), "active_session", None)
                if sandbox is not None and getattr(sandbox, "status", "running") == "running":
                    reason = "a sandbox session is running"
    except Exception:  # noqa: BLE001 -- a broken probe must not wedge the headset controls
        return None
    return f"Cannot connect or disconnect the headset now: {reason}" if reason else None


def persist_arm_headset_preparation(block: dict | None) -> None:
    """Durably write the Arm's ``headset_preparation`` block (additive evidence,
    next to the headset marker). Never raises."""
    if block is None:
        return
    try:
        import json
        import os
        from datetime import datetime, timezone
        from pathlib import Path

        from vr import quest_control

        path = Path(quest_control.VR_DIAGNOSTICS_DIR) / "arm_headset_preparation.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"schema": "arm_headset_preparation.v1",
                "recorded_at": datetime.now(timezone.utc).isoformat(), "headset_preparation": block}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        logger.warning("[headset-session] could not persist the Arm headset block", exc_info=True)
