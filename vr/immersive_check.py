"""Shared headset-check pieces used by the headset response check.

HISTORY: this module used to hold the separate Pre-run "Headset immersive
check" (operator request). that
step is folded into the run (:func:`vr.refresh_response_check.
run_headset_response_check_in_immersive`) verified immersive entry, the
white-screen check, the twelve refresh-rate changes, the page-level
exit. The separate check, its routes, its record type and its Arm lookup are
removed; what remains here is exactly what reuses:

* :func:`check_page_url` -- the check page at the fixed headset origin;
* :func:`prepare_headset_for_entry` -- the headset-prepared verification
  (read-only, never applies or restores), USB debugging authorised
   reverse tunnel
* :func:`judge_white_scene` -- screen-grab judged by
  ``vr.immersive_hardware_verification.is_white_scene`` with the named pass
  marks in ``vr.immersive_check_settings`` (moved, not changed);
* :func:`leave_immersive_page_level` -- the page-level exit confirmed by
  the page's own ``xr_session_state == "ended"`` report.

No marker is written to any EEG stream and no sandbox session is created: the
check page is addressed by its own id on the WebSocket only.
"""

from __future__ import annotations

import os
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image

from vr.immersive_check_settings import (
    STIMULUS_DISPLAY_COLOUR,
    WHITE_BRIGHTNESS_PASS_MARK,
    WHITE_FRACTION_PASS_MARK,
)
from vr.immersive_hardware_verification import is_white_scene
from vr.quest_control import DEVTOOLS_FIXED_ORIGIN_PORT

#: How long to wait for the page to report it left immersive, per attempt.
EXIT_CONFIRM_TIMEOUT_S = 8.0
EXIT_POLL_INTERVAL_S = 0.25
#: Refresh-rate target named in the check page URL (Quest 2 default rate).
CHECK_PAGE_RATE_HZ = 72
CHECK_PAGE_DURATION_S = 60


def check_page_url(check_id: str) -> str:
    """The check page at the fixed headset origin. ``mode=sandbox`` +
    ``colors=<stimulus colour>`` makes vr.html show the stimulus colour on
    load; ``session=<check_id>`` addresses it on the WebSocket only."""
    from urllib.parse import urlencode

    query = urlencode(
        {
            "mode": "sandbox",
            "session": check_id,
            "rate": CHECK_PAGE_RATE_HZ,
            "colors": STIMULUS_DISPLAY_COLOUR,
            "dur": CHECK_PAGE_DURATION_S,
        }
    )
    return f"http://127.0.0.1:{DEVTOOLS_FIXED_ORIGIN_PORT}/vr.html?{query}"


def judge_white_scene(
    quest: Any, *, check_id: str, directory: Path, step: "StepRecorder",
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """The white-screen check: grab the headset screen and judge it with
    ``is_white_scene`` (left eye) against the named pass marks.

    Returns ``{"seen": bool, "fraction_white", "mean_brightness",
    "screenshot_path", "reason"}``; ``reason`` is a plain-English sentence
    when ``seen`` is false. Records one ``white_scene`` step."""
    t0 = clock()
    result: dict[str, Any] = {
        "seen": False, "fraction_white": None, "mean_brightness": None,
        "screenshot_path": None, "reason": None,
        "pass_marks": {"brightness": WHITE_BRIGHTNESS_PASS_MARK, "fraction": WHITE_FRACTION_PASS_MARK},
        "stimulus_display_colour": STIMULUS_DISPLAY_COLOUR,
    }
    shot = quest.screenshot_png()
    if shot.get("status") != "ok" or not shot.get("content"):
        step("white_scene", "error", shot.get("message") or "capture failed", t0)
        result["reason"] = "Could not capture the headset screen to judge the colour."
        return result
    image = Image.open(BytesIO(shot["content"]))
    verdict = is_white_scene(image, eye="left")
    directory.mkdir(parents=True, exist_ok=True)
    shot_path = directory / f"{check_id}.png"
    shot_path.write_bytes(shot["content"])
    result.update(
        seen=bool(verdict["white"]),
        fraction_white=verdict["fraction_white"],
        mean_brightness=verdict["mean_brightness"],
        screenshot_path=str(shot_path),
    )
    step(
        "white_scene",
        "ok" if verdict["white"] else "error",
        {"fraction_white": verdict["fraction_white"], "mean_brightness": verdict["mean_brightness"]},
        t0,
    )
    if not verdict["white"]:
        result["reason"] = (
            f"The headset did not show the {STIMULUS_DISPLAY_COLOUR} stimulus: "
            f"{verdict['fraction_white']:.2f} of pixels were white "
            f"(needs {WHITE_FRACTION_PASS_MARK})."
        )
    return result


StepRecorder = Callable[[str, str, Any, float], None]

#: Default for ``leave_immersive_page_level(owned_needle=...)``: clear the
#: needle unconditionally (the Headset immersive check's existing behaviour).
_ANY_NEEDLE = object()


def prepare_headset_for_entry(
    quest: Any, step: StepRecorder, *, clock: Callable[[], float] = time.monotonic
) -> Optional[tuple[str, str]]:
    """Steps 1-2 of every hands-off headset check on Pre-run (this check and
    the headset response check, ``vr.refresh_response_check``)
    the headset must already be prepared (Guardian paused, stay-on
    proximity override, applied once at connect by
    :class:`vr.quest_preparation.QuestPreparation`). This only VERIFIES that
    (``quest.preparation.verify``) it never applies, never restores. Then
    USB debugging authorised and the reverse tunnel for the fixed origin
    127.0.0.1:8000. Each step is recorded through ``step(name, result, detail,
    t0)``.

    Returns ``None`` when all three are fine, otherwise ``(stage, reason)``:
    a short plain-English stage name and the full plain-English reason."""
    t0 = clock()
    verdict = quest.preparation.verify()
    step("headset_prepared", "ok" if verdict.ready else "error", verdict.message, t0)
    if not verdict.ready:
        return (
            "headset showing its tracking message"
            if verdict.failed_setting == "tracking_dialog"
            else "headset not prepared",
            verdict.message,
        )

    t0 = clock()
    adb = quest.adb_status()
    authorised = bool(adb.get("authorized"))
    step("adb_authorised", "ok" if authorised else "error", adb.get("message"), t0)
    if not authorised:
        return (
            "headset not authorised for USB debugging",
            "The headset is not authorised for USB debugging: "
            f"{adb.get('message') or 'no authorised device'}",
        )

    t0 = clock()
    host_port = int(os.getenv("EEG_PORT") or DEVTOOLS_FIXED_ORIGIN_PORT)
    tunnel = quest.reverse_port(DEVTOOLS_FIXED_ORIGIN_PORT, host_port=host_port)
    ok = tunnel.get("status") == "ok"
    step("reverse_tunnel", "ok" if ok else "error", tunnel.get("message"), t0)
    if not ok:
        return (
            "USB reverse tunnel to 127.0.0.1:8000 not up",
            "The USB reverse tunnel to 127.0.0.1:8000 is not up: "
            f"{tunnel.get('message') or 'no detail'}",
        )
    return None


def _page_reports_ended(quest: Any) -> bool:
    """Has the page reported ``xr_session_state == "ended"`` since the last
    ``clear_page_report``? Reads the sticky session-state event first (a
    later button-position report from the page replaces the plain page
    report and used to hide a real ``ended``; item 1c), then the plain
    report for a quest object that has no sticky event."""
    getter = getattr(quest, "get_xr_session_event", None)
    if callable(getter):
        event = getter() or {}
        if event.get("xr_session_state") == "ended":
            return True
    report = quest.get_page_report() or {}
    return report.get("xr_session_state") == "ended"


def leave_immersive_page_level(
    quest: Any,
    page_id: str,
    send_exit: Callable[[str], int],
    step: StepRecorder,
    *,
    exit_confirm_timeout_s: float = EXIT_CONFIRM_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    owned_needle: Any = _ANY_NEEDLE,
) -> bool:
    """Leave immersive with the page-level exit (``vr_cmd`` action
    ``exit_immersive`` -> ``xrSession.end``) sent to the page addressed by
    ``page_id``, confirmed by the page's own ``xr_session_state == "ended"``
    report and re-sent ONCE if unconfirmed. The browser is NEVER
    force-stopped and no extra ``am start`` is issued.

    Records one ``exit_immersive`` step (``ok`` / ``emulated`` / ``error``)
    and returns whether the exit is confirmed. On a confirmed (or emulated)
    exit the recorded immersive needle is cleared: no XR session remains, so
    a later bare ``set_page_refresh_rate`` must not target this page.
    With ``owned_needle`` given (the check, review), the
    needle is cleared only while it still equals the caller's own: a needle
    another entry recorded in the meantime is left alone."""

    def clear_needle() -> None:
        if owned_needle is _ANY_NEEDLE or getattr(quest, "_immersive_needle", None) == owned_needle:
            quest._immersive_needle = None

    t0 = clock()
    confirmed = False
    reached_total = 0
    for _attempt in (1, 2):
        try:
            quest.clear_page_report()
            reached_total += int(send_exit(page_id) or 0)
        except Exception as exc:  # pragma: no cover - defensive
            step("exit_immersive_error", "error", f"{type(exc).__name__}: {exc}", t0)
            break
        if quest.is_emulator_enabled and reached_total == 0:
            break  # the emulator has no real page to answer: nothing to wait for
        waited = 0.0
        while waited <= exit_confirm_timeout_s:
            if _page_reports_ended(quest):
                confirmed = True
                break
            sleep(EXIT_POLL_INTERVAL_S)
            waited += EXIT_POLL_INTERVAL_S
        if confirmed:
            break
    if not confirmed and quest.is_emulator_enabled and reached_total == 0:
        # The emulator has no real page to leave: nothing to confirm.
        step("exit_immersive", "emulated", "no emulator page to exit", t0)
        clear_needle()
        return True
    if confirmed:
        step("exit_immersive", "ok", "page reported the immersive session ended", t0)
        clear_needle()
        return True
    step("exit_immersive", "error", f"clients reached={reached_total}; no 'ended' report", t0)
    return False
