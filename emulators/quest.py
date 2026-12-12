"""Stateful Meta Quest 2 emulator for lab and report smoke tests."""

from __future__ import annotations

import json
import struct
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from eeg.contracts.scientific_design import REFRESH_RATES_HZ


QUEST_EMULATOR_SERIAL = "SYNTH-QUEST2-USB"
QUEST_EMULATOR_MODEL = "Meta Quest 2 Emulator"
QUEST_EMULATOR_SOURCE = "quest_headset_emulator"
DEFAULT_DISPLAY_BRIGHTNESS_PERCENT = 100
SUPPORTED_REFRESH_RATES = set(REFRESH_RATES_HZ)

# Synthetic VR transport-boundary link-loss fault injection (51-VR). These
# mirror the two failure shapes the real detector must tell apart -- see
# `vr.link_loss_detector` -- so the emulator can drive both without real
# hardware:
#   "get_state_error"  -- `adb get-state` errors/raises (daemon cannot reach
#                          the device transport at all).
#   "empty_devices"     -- `adb devices -l` returns no rows while the daemon
#                          itself is still reachable.
LINK_FAULT_GET_STATE_ERROR = "get_state_error"
LINK_FAULT_EMPTY_DEVICES = "empty_devices"
SUPPORTED_LINK_FAULTS = {None, LINK_FAULT_GET_STATE_ERROR, LINK_FAULT_EMPTY_DEVICES}
# read-back fault injection: the named setting's write is accepted but
# does not take effect, so the read-back disagrees with what was written.
SUPPORTED_READBACK_FAULTS = {None, "guardian_pause", "stay_on_while_plugged_in", "proximity_override", "screen_off_timeout"}
VISUAL_RGB = {
    "BLACK": (0, 0, 0),
    "GRAY": (128, 128, 128),
    "RED": (255, 0, 0),
    "YELLOW": (255, 255, 0),
    "WHITE": (255, 255, 255),
}


def _clamp_int(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, int(value)))


def _visual_from_color(value: Optional[str]) -> str:
    raw = str(value or "WHITE").strip().upper()
    if raw.startswith("#") and len(raw) == 7:
        hex_map = {
            "#000000": "BLACK",
            "#808080": "GRAY",
            "#FF0000": "RED",
            "#FFFF00": "YELLOW",
            "#FFFFFF": "WHITE",
        }
        return hex_map.get(raw, "GRAY")
    if raw in {*VISUAL_RGB.keys(), "NOISE"}:
        return raw
    return "WHITE"


def _make_png(width: int, height: int, visual_state: str, brightness_percent: int, seed: int) -> bytes:
    brightness = max(0.02, min(1.0, brightness_percent / 100.0))
    state = _visual_from_color(visual_state)
    rgb = VISUAL_RGB.get(state, (0, 0, 0))
    rows = bytearray()

    for y in range(height):
        rows.append(0)
        for x in range(width):
            if state == "NOISE":
                n = (x * 73856093) ^ (y * 19349663) ^ (seed * 83492791)
                pixel = ((n >> 16) & 255, (n >> 8) & 255, n & 255)
            else:
                pixel = rgb
            rows.extend(_clamp_int(round(channel * brightness), 0, 255) for channel in pixel)

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind)
        crc = zlib.crc32(payload, crc)
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


@dataclass
class SyntheticQuestHeadset:
    """A stateful stand-in for the Quest 2 ADB surface used by this app."""

    enabled: bool = False
    serial: str = QUEST_EMULATOR_SERIAL
    model: str = QUEST_EMULATOR_MODEL
    refresh_rate_hz: int = 90
    synthetic_active_rate_hz: int = 90
    #: ``debug.oculus.refreshRate``. None = legacy (follows the rate)
    #: 0 = released (the page's own request governs); N = pinned at N Hz, which
    #: overrides a differing page request exactly as the real display does.
    refresh_property_hz: Optional[int] = None
    #: One-shot: the rate the synthetic settle is sized from, set by the service
    #: when its property setprop has already moved ``refresh_rate_hz``.
    settle_from_hz: Optional[int] = None
    brightness_percent: int = DEFAULT_DISPLAY_BRIGHTNESS_PERCENT
    wakefulness: str = "Awake"
    stay_on: bool = False
    # Item 3 (headset sleep settings): the two raw settings the Arm-time
    # save/restore round-trips. ``None`` = unset (real device prints "null").
    screen_off_timeout_ms: Optional[int] = 15000
    stay_on_while_plugged_in: Optional[int] = 0
    proximity_closed: bool = False
    #: Hardware session 14: the physical panel (Display #0) and
    #: the vrpowermanager State, as ``dumpsys window`` / ``dumpsys
    #: vrpowermanager`` report them. Awake -> ON/HEADSET_MOUNTED, Asleep ->
    #: OFF/STANDBY. Test knobs: ``display_off_polls`` keeps the panel OFF
    #: (power WARM_UP) for that many ``dumpsys window`` reads after a wake
    #: (a slow wake); ``display_never_on`` never lets it come on;
    #: ``display_signals_readable=False`` models a firmware whose dumps carry
    #: neither signal.
    display_off_polls: int = 0
    display_never_on: bool = False
    display_signals_readable: bool = True
    browser_running: bool = False
    immersive: bool = False
    guardian_visible: bool = False
    # Guardian pause (``debug.oculus.guardian_pause``; ``None`` = unset
    # as on a fresh real headset), the virtual-proximity override, and whether
    # the headset has lost tracking. The tracking dialog is up when tracking is
    # lost and Guardian is not paused (see :meth:`dialog_up`).
    guardian_pause: Optional[int] = None
    proximity_override: bool = False
    tracking_lost: bool = False
    # Item 8: firmware identity, as read from the real Quest 2
    # Read-only; recorded, never gated.
    build_fingerprint: Optional[str] = (
        "oculus/hollywood/hollywood:14/UP1A.231005.007.A1/52175280039900150:user/"
        "abl_signing_keys:release,amss_signing_keys:release,release-keys"
    )
    package_versions: dict = field(default_factory=lambda: {
        "com.oculus.systemux": "204.0.0.200.1183",
        "com.oculus.vrshell": "204.0.0.704.431",
        "com.oculus.guardian": "204.0.0.236.430",
    })
    # Fault injection: name of one preparation setting whose writes are
    # accepted by the shell but do not stick (read-back shows the old value).
    # One of ``SUPPORTED_READBACK_FAULTS``.
    readback_fault: Optional[str] = None
    current_url: Optional[str] = None
    visual_state: str = "WHITE"
    # G6: the excluded evidence panel drawn between epochs (vr.html #evidenceOverlay).
    evidence_overlay_visible: bool = False
    # G6 fault injection (vr review V6): ``"lost"`` never acknowledges a hide;
    # ``"late_once"`` loses the first numbered hide's ACK and answers re-sent ones;
    # ``"stuck_visible"`` leaves the panel showing and says so in the ACK.
    evidence_overlay_ack_fault: Optional[str] = None
    _evidence_overlay_hides_seen: int = 0
    link_fault: Optional[str] = None
    # Hardware session 4 item 1: overnight, `am start` of a fresh URL left
    # the Oculus Browser tab showing the OLD page -- the intent was
    # accepted but the tab did not navigate. When True, `am start` still
    # marks the browser running/awake but does NOT update `current_url`,
    # so `dumpsys activity activities` (below) keeps reporting the stale
    # URL -- letting tests drive the stale-page path through the same
    # emulator used everywhere else.
    browser_navigation_stuck: bool = False
    # Ledger (session 13f) "page fetched, never answers". The number of
    # browser lifetimes, starting with the current one, whose experiment page
    # loads but never answers DevTools ``Runtime.evaluate`` (real error text:
    # "DevTools WebSocket transport failed: timed out in 20.0s"). Only a
    # browser force-stop ends a lifetime, as on the real headset; ``0`` = no
    # fault.
    page_hang_faults: int = 0

    def set_enabled(self, enabled: bool) -> dict:
        next_enabled = bool(enabled)
        if next_enabled and not self.enabled:
            self.reset_runtime()
        self.enabled = next_enabled
        return self.status()

    def reset_runtime(self) -> None:
        self.evidence_overlay_visible = False
        self._evidence_overlay_hides_seen = 0
        self.refresh_rate_hz = 90
        self.synthetic_active_rate_hz = 90
        self.refresh_property_hz = None
        self.brightness_percent = DEFAULT_DISPLAY_BRIGHTNESS_PERCENT
        self.wakefulness = "Awake"
        self.stay_on = False
        self.screen_off_timeout_ms = 15000
        self.stay_on_while_plugged_in = 0
        self.proximity_closed = False
        self.display_off_polls = 0
        self.display_never_on = False
        self.display_signals_readable = True
        self.browser_running = False
        self.immersive = False
        self.guardian_visible = False
        self.guardian_pause = None
        self.proximity_override = False
        self.tracking_lost = False
        self.readback_fault = None
        self.current_url = None
        self.visual_state = "WHITE"
        self.link_fault = None
        self.page_hang_faults = 0
        self.browser_navigation_stuck = False

    def inject_link_fault(self, fault: Optional[str]) -> dict:
        """Arm (or clear, with ``None``) a synthetic VR transport link fault.

        Testable stand-in for a real Quest going unreachable over ADB, for
        the two failure shapes `vr.link_loss_detector.VrLinkLossDetector`
        must tell apart. See `SUPPORTED_LINK_FAULTS`.
        """
        normalized = str(fault).strip() if fault else None
        if normalized not in SUPPORTED_LINK_FAULTS:
            raise ValueError(f"Unsupported VR link fault '{fault}'")
        self.link_fault = normalized
        return self.status()

    def inject_page_hang_fault(self, count: int = 1) -> dict:
        """Arm (``count`` > 0) or clear (``0``) the "page fetched, never
        answers" fault for the next ``count`` browser lifetimes (ledger).
        Each browser force-stop ends one lifetime."""
        self.page_hang_faults = max(0, int(count))
        return self.status()

    def physical_panel_state(self, *, consume: bool = False) -> tuple[str, str]:
        """``(Display #0 state, vrpowermanager State)``. ``consume`` counts
        one ``dumpsys window`` read against ``display_off_polls``."""
        if self.wakefulness != "Awake":
            return "OFF", "STANDBY"
        if self.display_never_on:
            return "OFF", "WARM_UP"
        if self.display_off_polls > 0:
            if consume:
                self.display_off_polls -= 1
            return "OFF", "WARM_UP"
        return "ON", "HEADSET_MOUNTED"

    def browser_force_stopped(self) -> None:
        """A browser force-stop (ADB ``am force-stop com.oculus.browser`` or
        :meth:`stop_browser`): the browser and its immersive session end, and
        one hung browser lifetime (if any) is over."""
        self.browser_running = False
        self.immersive = False
        if self.page_hang_faults > 0:
            self.page_hang_faults -= 1

    def inject_readback_fault(self, setting: Optional[str]) -> dict:
        """Arm (or clear, with ``None``) a read-back fault: writes to the
        named preparation setting are accepted but do not stick."""
        normalized = str(setting).strip() if setting else None
        if normalized not in SUPPORTED_READBACK_FAULTS:
            raise ValueError(f"Unsupported read-back fault '{setting}'")
        self.readback_fault = normalized
        return self.status()

    def dialog_up(self) -> bool:
        """Is the Guardian tracking dialog on screen? Up when forced
        (``guardian_visible``) or when tracking is lost and Guardian is not
        paused; a paused Guardian (``guardian_pause`` 1) suppresses it."""
        if self.guardian_visible:
            return True
        return bool(self.tracking_lost) and self.guardian_pause != 1

    def clear_link_fault(self) -> dict:
        return self.inject_link_fault(None)

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "emulated": self.enabled,
            "synthetic": self.enabled,
            "source": QUEST_EMULATOR_SOURCE if self.enabled else "quest_adb",
            "serial": self.serial if self.enabled else None,
            "model": self.model if self.enabled else None,
            "refresh_rate_hz": self.refresh_rate_hz,
            "requested_target_rate_hz": self.refresh_rate_hz,
            "synthetic_active_rate_hz": self.synthetic_active_rate_hz,
            "brightness_percent": self.brightness_percent,
            "wakefulness": self.wakefulness,
            "stay_on": self.stay_on,
            "screen_off_timeout_ms": self.screen_off_timeout_ms,
            "stay_on_while_plugged_in": self.stay_on_while_plugged_in,
            "proximity_closed": self.proximity_closed,
            "browser_running": self.browser_running,
            "browser_is_visible_vr": self.browser_running and self.immersive and self.wakefulness == "Awake",
            "immersive": self.immersive,
            "guardian_visible": self.dialog_up(),
            "guardian_pause": self.guardian_pause,
            "proximity_override": self.proximity_override,
            "tracking_lost": self.tracking_lost,
            "readback_fault": self.readback_fault,
            "visual_state": self.visual_state,
            "current_url": self.current_url,
            "link_fault": self.link_fault,
            "page_hang_faults": self.page_hang_faults,
            "message": "Quest headset emulator is active; all headset data and captures are synthetic." if self.enabled else "Quest headset emulator is disabled.",
        }

    def recording_metadata(self) -> dict:
        return {
            "quest_headset": {
                "source": QUEST_EMULATOR_SOURCE if self.enabled else "quest_adb",
                "synthetic": self.enabled,
                "emulated": self.enabled,
                "serial": self.serial if self.enabled else None,
                "model": self.model if self.enabled else None,
                "refresh_rate_hz": self.refresh_rate_hz,
                "requested_target_rate_hz": self.refresh_rate_hz,
                "synthetic_active_rate_hz": self.synthetic_active_rate_hz,
                "brightness_percent": self.brightness_percent,
                "visual_state": self.visual_state,
            }
        }

    def with_marker(self, data: dict) -> dict:
        return {
            **data,
            "emulated": True,
            "synthetic": True,
            "source": QUEST_EMULATOR_SOURCE,
            "quest_emulator": self.status(),
        }

    def brightness_status(self) -> dict:
        value = _clamp_int(round(self.brightness_percent * 255 / 100), 1, 255)
        return self.with_marker(
            {
                "status": "ok",
                "serial": self.serial,
                "screen_brightness": str(value),
                "screen_brightness_for_vr": str(value),
                "screen_brightness_mode": "0",
                "percent": self.brightness_percent,
            }
        )

    def set_brightness(self, percent: int) -> dict:
        self.brightness_percent = _clamp_int(percent, 1, 100)
        return self.with_marker(
            {
                "status": "ok",
                "message": f"Synthetic Quest brightness set to {self.brightness_percent}%.",
                "serial": self.serial,
                "brightness": self.brightness_status(),
            }
        )

    def wake(self) -> dict:
        self.wakefulness = "Awake"
        return self.with_marker({"status": "ok", "message": "Synthetic wake keyevent applied.", "serial": self.serial})

    def sleep(self) -> dict:
        self.wakefulness = "Asleep"
        self.immersive = False
        return self.with_marker({"status": "ok", "message": "Synthetic sleep keyevent applied.", "serial": self.serial})

    def continue_without_tracking(self, *, fallback_tap: bool = False) -> dict:
        self.guardian_visible = False
        return self.with_marker(
            {
                "status": "ok",
                "message": "Synthetic Guardian continue-without-tracking accepted.",
                "serial": self.serial,
                "x": 250,
                "y": 467,
                "fallback_tap": bool(fallback_tap),
            }
        )

    def stop_browser(self) -> dict:
        self.browser_force_stopped()
        return self.with_marker({"status": "ok", "message": "Synthetic Oculus Browser force-stopped.", "serial": self.serial})

    def launch_url(self, url: str) -> dict:
        self.current_url = url
        self.browser_running = True
        self.wakefulness = "Awake"
        self._ingest_launch_url(url)
        return self.with_marker({"status": "ok", "message": f"Synthetic launch intent accepted for {url}.", "serial": self.serial, "details": url})

    def vr_focus_status(self) -> dict:
        visible = self.browser_running and self.immersive and self.wakefulness == "Awake"
        browser = "Process: com.oculus.browser UID: 10041, PID: 4242" if self.browser_running else None
        return self.with_marker(
            {
                "status": "ok",
                "serial": self.serial,
                "window_focus": "com.oculus.browser" if self.browser_running else None,
                "top_activity": "com.oculus.browser" if self.browser_running else "com.oculus.home",
                "immersive_app": browser if self.immersive else None,
                "rendering_clients": browser if visible else None,
                "browser_is_immersive": self.immersive,
                "browser_is_rendering": visible,
                "browser_is_visible_vr": visible,
            }
        )

    def screenshot_png(self) -> dict:
        seed = int(time.time() * 10) + self.synthetic_active_rate_hz + self.brightness_percent
        return self.with_marker({"status": "ok", "serial": self.serial, "content": _make_png(640, 360, self.visual_state, self.brightness_percent, seed)})

    def telemetry(self) -> dict:
        return {
            "synthetic": True,
            "source": QUEST_EMULATOR_SOURCE,
            "session_id": "quest-emulator",
            "model": self.model,
            "refresh_rate": self.synthetic_active_rate_hz,
            "activeRate": self.refresh_rate_hz,
            "requested_target_rate_hz": self.refresh_rate_hz,
            "synthetic_active_rate_hz": self.synthetic_active_rate_hz,
            "frameDrops": 0,
            "visual_state": self.visual_state,
            "brightness_percent": self.brightness_percent,
            "timestamp": time.time(),
        }

    def protocol_condition_ack(
        self,
        *,
        run_id: str,
        session_id: Optional[str],
        hypothesis_name: Optional[str],
        condition_id: str,
        sequence_index: int,
        condition: dict,
        apply_rate: bool = True,
    ) -> Optional[dict]:
        if not self.enabled:
            return None

        condition_payload = dict(condition or {})
        visual_state = _visual_from_color(condition_payload.get("visual_state"))
        rate_hz = condition_payload.get("rate_hz")
        try:
            normalized_rate = int(rate_hz)
        except (TypeError, ValueError):
            normalized_rate = self.refresh_rate_hz
        if normalized_rate not in SUPPORTED_REFRESH_RATES:
            normalized_rate = self.refresh_rate_hz

        # Phase 6B has already applied the deterministic physical rate through
        # the refresh coordinator. Its visual-only ACK must not overwrite a
        # synthetic fallback active rate with the requested condition.
        self.set_condition(
            visual_state=visual_state,
            rate_hz=normalized_rate if apply_rate else None,
        )
        return self.with_marker(
            {
                "type": "protocol_visual_applied.v1",
                "ack_semantics": "visual_state_applied_only",
                "run_id": str(run_id),
                "session_id": str(session_id or run_id),
                "hypothesis_name": hypothesis_name,
                "condition_id": str(condition_id),
                "sequence_index": int(sequence_index),
                "visual_state": self.visual_state,
                "rate_hz": self.refresh_rate_hz,
                "requested_target_rate_hz": normalized_rate,
                "synthetic_active_rate_hz": self.synthetic_active_rate_hz,
                "activeColor": self.visual_state,
                "activeRate": self.refresh_rate_hz,
                "condition": condition_payload,
                "timestamp": time.time(),
                "message": "Synthetic WebXR condition ACK generated by Quest emulator.",
            }
        )

    def apply_evidence_overlay(
        self, *, visible: bool, run_id: str, session_id: Optional[str] = None,
        ack_condition_id: Optional[str] = None, sequence_index: Optional[int] = None,
    ) -> Optional[dict]:
        """Show or hide the evidence panel, as ``static/vr.html`` ``applyEvidenceOverlay``.

        G6: a hide that names ``ack_condition_id`` is acknowledged like the page does
        (``static/vr_runner.js`` ``evidenceOverlayHiddenAck``), reporting the panel state
        the emulated page now holds. A show, or a hide without an id, is not acknowledged.
        """

        if not self.enabled:
            return None
        self.visual_state = "WHITE"
        stuck = self.evidence_overlay_ack_fault == "stuck_visible" and self.evidence_overlay_visible
        self.evidence_overlay_visible = bool(visible) or stuck
        if visible or not ack_condition_id:
            return None
        self._evidence_overlay_hides_seen += 1
        if self.evidence_overlay_ack_fault == "lost":
            return None
        if self.evidence_overlay_ack_fault == "late_once" and self._evidence_overlay_hides_seen == 1:
            return None
        return self.with_marker({
            "type": "protocol_visual_applied.v1",
            "ack_semantics": "evidence_overlay_hidden",
            "run_id": str(run_id),
            "session_id": str(session_id or run_id),
            "condition_id": str(ack_condition_id),
            "sequence_index": sequence_index,
            "visual_state": self.visual_state,
            "evidence_overlay_visible": self.evidence_overlay_visible,
            "timestamp": time.time(),
            "message": "Synthetic evidence-panel hide ACK generated by Quest emulator.",
        })

    def set_condition(self, *, visual_state: Optional[str] = None, rate_hz: Optional[int] = None) -> Optional[dict]:
        if not self.enabled:
            return None
        if visual_state is not None:
            self.visual_state = _visual_from_color(visual_state)
        if rate_hz is not None and int(rate_hz) in SUPPORTED_REFRESH_RATES:
            self.refresh_rate_hz = int(rate_hz)
            self.synthetic_active_rate_hz = int(rate_hz)
        return self.status()

    #: emulator response path: deterministic synthetic settle, in the
    #: range the real headset showed (0.43-1.0 s), well
    #: inside the check's own 2.0 s block threshold (which is never touched).
    SYNTHETIC_SETTLE_BASE_S = 0.40
    SYNTHETIC_SETTLE_PER_HZ_S = 0.005

    def set_page_refresh_rate(self, hz: int) -> tuple[float, float]:
        """Synthetic stand-in for the page's ``setTargetRate`` round trip:
        returns ``(t_command, t_ack)`` with a deterministic settle that grows
        with the size of the rate change. Raises ``RuntimeError`` when the
        emulator is disabled and ``ValueError`` for an out-of-set rate, like
        the real path. Nothing here is a measurement of a physical display."""
        if not self.enabled:
            raise RuntimeError("Quest emulator is not enabled.")
        rate = int(hz)
        if rate not in SUPPORTED_REFRESH_RATES:
            raise ValueError(f"Unsupported refresh rate {hz!r} Hz.")
        prop = self.refresh_property_hz
        if prop and prop != rate:
            # a lingering non-zero property overrides the page request
            # same message as the real DevTools path.
            raise RuntimeError(
                f"page did not acknowledge target rate {rate} Hz within 5s "
                f"(last observed frameRate={float(self.synthetic_active_rate_hz)!r}); "
                f"debug.oculus.refreshRate={prop} is overriding the request"
            )
        base = self.refresh_rate_hz if self.settle_from_hz is None else int(self.settle_from_hz)
        self.settle_from_hz = None
        settle_s = self.SYNTHETIC_SETTLE_BASE_S + self.SYNTHETIC_SETTLE_PER_HZ_S * abs(rate - base)
        t_command = time.monotonic()
        self.refresh_rate_hz = rate
        self.synthetic_active_rate_hz = rate
        return (t_command, t_command + settle_s)

    def _ingest_launch_url(self, url: str) -> None:
        try:
            params = parse_qs(urlparse(url).query)
        except Exception:
            return
        rate = (params.get("rate") or params.get("hz") or [None])[0]
        colors = (params.get("colors") or params.get("color") or [None])[0]
        if rate:
            try:
                normalized_rate = int(float(rate))
            except ValueError:
                normalized_rate = self.refresh_rate_hz
            if normalized_rate in SUPPORTED_REFRESH_RATES:
                self.refresh_rate_hz = normalized_rate
                self.synthetic_active_rate_hz = normalized_rate
        if colors:
            first_color = str(colors).split(",")[0]
            self.visual_state = _visual_from_color(first_color)


@dataclass(frozen=True)
class _SyntheticTab:
    url: str


class SyntheticQuestDevTools:
    """The emulator's stand-in for the headset browser's DevTools socket.

    ``QuestService`` uses it in place of ``vr.browser_devtools.BrowserDevTools``
    when the emulator is enabled (there is no real browser page to reach), so
    the experiment's own immersive-entry function
    (``enter_immersive_verified`` / ``launch_and_enter_immersive``) can run
    end to end against the emulator. It holds the one "tab" the emulated
    ``am start`` opened, and on the trusted enter gesture reports a started
    WebXR session exactly as the real page does (``report_page``)."""

    def __init__(self, headset: SyntheticQuestHeadset, report_page) -> None:
        self._headset = headset
        self._report_page = report_page

    def _nonce(self) -> Optional[str]:
        try:
            return (parse_qs(urlparse(self._headset.current_url or "").query).get("_imm_nonce") or [None])[0]
        except Exception:
            return None

    def open_page(self, url: str) -> dict:
        self._headset.launch_url(url)
        return {"status": "ok"}

    def list_tabs(self, *, deadline: Optional[float] = None) -> list:
        return [_SyntheticTab(self._headset.current_url)] if self._headset.current_url else []

    def close_tabs_by_origin(self, origin: str) -> dict:
        return {"closed": []}

    def close_stale_tabs(self, keep_needle: str) -> dict:
        return {"closed": []}

    def wait_for_scene(self, needle: str, *, timeout_s: float = 30.0, poll_interval_s: float = 0.5) -> dict:
        # The emulated page is "loaded" the instant it is launched -- unless
        # the "page fetched, never answers" fault is armed (ledger)
        # then the tab is there but DevTools evaluate never answers, exactly
        # the session-13f shape, so the page is reported UNRESPONSIVE.
        if self._headset.current_url and self._headset.page_hang_faults > 0:
            return {
                "ready": False,
                "error": "DevTools WebSocket transport failed: timed out in 20.0s",
                "unresponsive": True,
                "waited_s": 0.0,
            }
        loaded = bool(self._headset.current_url)
        return {"ready": loaded, "error": None if loaded else "no page launched",
                "unresponsive": False, "waited_s": 0.0}

    def enter_immersive(self, needle: str) -> dict:
        self._headset.immersive = True
        self._report_page(
            {
                "xr_session_state": "started",
                "refresh_rate_hz": float(self._headset.synthetic_active_rate_hz),
                "attempt_nonce": self._nonce(),
            }
        )
        return {"ok": True, "error": None}

    def xr_state(self, needle: str) -> dict:
        return {
            "vrMode": bool(self._headset.immersive),
            "session": bool(self._headset.immersive),
            "frameRate": float(self._headset.synthetic_active_rate_hz),
            "error": None,
        }
