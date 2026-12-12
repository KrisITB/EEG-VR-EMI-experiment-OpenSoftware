"""prepare the Quest once at connect, keep it prepared, restore it on exit.

When the operator connects the real Quest 2, software prepares it over ADB
(software commands over USB only; every command goes through the
service's logging runner, so each is timestamped in the ADB command log)

* ``stay_on_while_plugged_in`` = 15 (stay awake while plugged)
* the virtual-proximity override ON (``prox_close`` broadcast), so the headset
  behaves as worn;
* Guardian paused (``setprop debug.oculus.guardian_pause 1``);
* (ledger) after the full read-back, the headset browser is
  force-stopped ONCE (``am force-stop com.oculus.browser``) so the session's
  first page launch is into a fresh browser; recorded as
  ``PreparationResult.browser_reset``. Not a setting: restore does not undo it.

Tracking is NOT switched off. The preparation is NOT restored between Runs: it
stays through the headset check, Arm and every Run, and is restored on
disconnect, campaign end, stop, failure and shutdown. A leftover preparation
(the marker file, kept in the VR runtime-state directory next to the ADB
command log) is restored first at the next connect.

Stable Python API (the software lane wires these into connect / disconnect /
Arm / shutdown; ``quest`` is the :class:`vr.quest_control.QuestService`, whose
``quest.preparation`` property returns the one :class:`QuestPreparation`)::

    prep = quest.preparation
    prep.prepare -> PreparationResult # connect
    prep.verify -> PreparationResult # headset check, Arm gate
    prep.restore(reason) -> PreparationResult # always writes normal values
    prep.restore_if_prepared(reason) -> PreparationResult # no-op (skipped) if no marker
    prep.record_block -> dict # ``headset_preparation`` record block
    prep.is_prepared -> bool # marker present

``reason`` is one of ``disconnect`` / ``campaign_end`` / ``stop`` / ``failure``
/ ``shutdown`` (free text is accepted; it is recorded). ``PreparationResult``
has ``ok``/``ready`` (the same truth), ``message`` (plain English; a failure is
``headset not prepared: <setting>`` or ``headset not restored: <setting>``),
``failed_setting``, ``found`` (what the headset had before), ``readback``,
``restored_leftover`` and ``to_dict``. Nothing here raises: a headset problem
is returned as a not-ready result.

``verify`` reads live state only. It never applies and never restores, so the
headset check (and Arm) can call it freely without changing the headset.

Restore always writes the declared :data:`QUEST_NORMAL_SETTINGS` -- never the
found values. ``setprop NAME ''`` is refused by the headset's shell, so an
unset Guardian pause is restored as ``0``.

``screen_off_timeout`` normal value: no baseline file recorded earlier
exists in the repository or its runtime state, so the Quest
default already used by this code base (15000 ms, ``FALLBACK_SCREEN_OFF_
TIMEOUT_MS`` in the restore) is declared. Preparation does not change the
screen-off timeout (stay-on 15 holds the screen); restore writes the declared
value and the record keeps what was found.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MARKER_FILENAME = "headset_preparation.json"
MARKER_SCHEMA = "quest_headset_preparation.v1"
#: Marker status: written BEFORE anything is applied, set to PREPARED only after
#: the full read-back passed. A marker without a status (older file) is APPLYING.
STATUS_APPLYING = "applying"
STATUS_PREPARED = "prepared"

#: What "normal" means for the settings touches. Restore always writes
#: these; the record separately keeps what was found.
QUEST_NORMAL_SETTINGS: dict[str, Any] = {
    "guardian_pause": 0,
    #: ``debug.oculus.refreshRate`` 0 = released. Runs set it per block
    #: and nothing else restores it; a lingering value overrides the response
    #: check's WebXR rate request.
    "refresh_rate_property": 0,
    "proximity_override": False,
    "stay_on_while_plugged_in": 0,
    "screen_off_timeout_ms": 15000,
}

#: What preparation applies.
PREPARED_SETTINGS: dict[str, Any] = {
    "guardian_pause": 1,
    "refresh_rate_property": 0,
    "proximity_override": True,
    "stay_on_while_plugged_in": 15,
}

# Bounded wait for the headset to report mWakefulness=Awake after the wake command.
WAKE_READBACK_TIMEOUT_S = 5.0
WAKE_POLL_INTERVAL_S = 0.5
GUARDIAN_PAUSE_PROP = "debug.oculus.guardian_pause"
REFRESH_RATE_PROP = "debug.oculus.refreshRate"
PROXIMITY_ENABLE_ACTION = "com.oculus.vrpowermanager.prox_close"
PROXIMITY_DISABLE_ACTION = "com.oculus.vrpowermanager.automation_disable"
#: Item 8: firmware identity recorded (never gated) in the record block.
FIRMWARE_PACKAGES = {
    "systemux": "com.oculus.systemux",
    "vrshell": "com.oculus.vrshell",
    "guardian": "com.oculus.guardian",
}
#: The headset browser package (force-stopped once at connect, ledger).
BROWSER_PACKAGE = "com.oculus.browser"
GUARDIAN_SERVICE = "com.oculus.guardian/com.oculus.vrguardianservice.VrGuardianService"
#: Text the Guardian tracking dialog shows (UIAutomator): its button and its heading.
TRACKING_DIALOG_TEXTS = ("Continue without tracking", "Finding position in room")

#: Session 13d: the refusal names the fix (Connect headset on the VR flight
#: deck, or Real on the side panel -- the same Connect).
NOT_PREPARED_MESSAGE = (
    "headset not prepared: it has not been prepared since connecting; "
    "press Connect headset (or select Real in the side panel)"
)

TRACKING_MESSAGE_REASON = (
    "The headset is showing its tracking message. Disconnect and reconnect the headset "
    "(this re-applies the preparation)"
)


class _ReadError(Exception):
    def __init__(self, setting: str, detail: str) -> None:
        super().__init__(f"{setting}: {detail}")
        self.setting = setting
        self.detail = detail


@dataclass
class PreparationResult:
    ok: bool
    message: str
    failed_setting: Optional[str] = None
    detail: Optional[str] = None
    reason: Optional[str] = None
    skipped: bool = False
    found: dict = field(default_factory=dict)
    readback: dict = field(default_factory=dict)
    marker_time: Optional[str] = None
    restored_leftover: Optional[dict] = None
    #: Ledger (d) the connect-time browser force-stop --
    #: ``{"step", "at", "status", "message"}`` (status ``ok`` / ``error`` /
    #: ``skipped`` + ``reason`` when a Run may be recording); ``None`` when
    #: prepare stopped before that step.
    browser_reset: Optional[dict] = None

    @property
    def ready(self) -> bool:
        return self.ok

    def to_dict(self) -> dict:
        data = asdict(self)
        data["ready"] = self.ok
        return data


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class QuestPreparation:
    """Prepare / verify / restore the Quest. See the module docstring."""

    def __init__(self, quest: Any, *, marker_path: Optional[Path] = None,
                 clock: Callable[[], str] = _now) -> None:
        self._quest = quest
        self._marker_override = None if marker_path is None else Path(marker_path)
        self._clock = clock
        # One preparation operation at a time (connect / disconnect / headset
        # check / Arm can arrive on different threads); re-entrant because
        # prepare restores a leftover through restore.
        self._lock = threading.RLock()

    def downgrade_leftover(self) -> bool:
        """Called ONCE by the live server at startup (never by constructing an
        instance: throwaway sessions share the marker path and must not touch it).
        A marker left "prepared" by a previous process is no longer a live
        connection: downgrade it so nothing is green until the operator presses
        Connect, which restores the leftover first. True if downgraded."""
        with self._lock:
            try:
                marker = self._read_marker()
                if marker and marker.get("status") == STATUS_PREPARED:
                    self._write_marker(marker.get("found") or {}, marker.get("serial") or "",
                                       STATUS_APPLYING, marker.get("marker_time"))
                    return True
            except Exception:  # noqa: BLE001 -- startup must not fail on a marker problem
                logger.warning("[quest-preparation] could not downgrade a leftover marker", exc_info=True)
            return False

    # -- marker --------------------------------------------------------------

    @property
    def marker_path(self) -> Path:
        if self._marker_override is not None:
            return self._marker_override
        from vr import quest_control  # lazy: resolved now, not at import

        return Path(quest_control.VR_DIAGNOSTICS_DIR) / MARKER_FILENAME

    def _read_marker(self) -> Optional[dict]:
        try:
            data = json.loads(self.marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("schema") != MARKER_SCHEMA:
            return None
        return data

    def _write_marker(self, found: dict, serial: str, status: str = STATUS_APPLYING,
                      marker_time: Optional[str] = None) -> str:
        marker_time = marker_time or self._clock()
        body = {
            "schema": MARKER_SCHEMA,
            "status": status,
            "marker_time": marker_time,
            "serial": serial,
            "emulated": bool(self._quest.is_emulator_enabled),
            "found": found,
            "applied": dict(PREPARED_SETTINGS),
        }
        path = self.marker_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(body, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return marker_time

    def _remove_marker(self) -> None:
        try:
            self.marker_path.unlink()
        except FileNotFoundError:
            pass

    def is_prepared(self) -> bool:
        """A marker exists (the headset may have been touched): needs restoring."""
        return self._read_marker() is not None

    def is_connected(self) -> bool:
        """The marker says the last preparation completed its full read-back."""
        marker = self._read_marker()
        return bool(marker) and marker.get("status") == STATUS_PREPARED

    def _marker_is_foreign(self, marker: dict, serial: str) -> bool:
        return (marker.get("serial") != serial
                or bool(marker.get("emulated")) != bool(self._quest.is_emulator_enabled))

    def _foreign_detail(self, marker: dict, serial: str) -> str:
        # Never auto-cleared: if that headset is gone for good, an operator removes the file.
        return (f"prepared {marker.get('serial')!r} (emulated={bool(marker.get('emulated'))}); "
                f"now {serial!r} (emulated={bool(self._quest.is_emulator_enabled)}). "
                f"If that headset is no longer attached, an operator must remove the marker file "
                f"{self.marker_path} -- it is not cleared automatically")

    # -- headset I/O ---------------------------------------------------------

    def _serial(self) -> str:
        device = self._quest._authorized_device()
        if device is None:
            raise _ReadError("headset", "no authorised headset is connected")
        return device["serial"]

    def _shell(self, serial: str, *args: str) -> str:
        return self._quest._runner.run(["adb", "-s", serial, "shell", *args]).stdout

    @staticmethod
    def _int_or_none(text: str, setting: str) -> Optional[int]:
        text = (text or "").strip()
        if text in ("", "null"):
            return None
        try:
            return int(text)
        except ValueError as exc:
            raise _ReadError(setting, f"unreadable value {text!r}") from exc

    def _read_proximity(self, serial: str) -> tuple[bool, Optional[str]]:
        out = self._shell(serial, "dumpsys", "vrpowermanager")
        match = re.search(r"Virtual proximity state:\s*([A-Za-z_]+)", out or "")
        state = match.group(1) if match else None
        return state == "CLOSE", state

    def _read(self, serial: str) -> dict:
        """Live read of every preparation setting. Raises :class:`_ReadError`."""
        try:
            guardian = self._int_or_none(self._shell(serial, "getprop", GUARDIAN_PAUSE_PROP), "guardian_pause")
            refresh_prop = self._int_or_none(
                self._shell(serial, "getprop", REFRESH_RATE_PROP), "refresh_rate_property")
            stay_on = self._int_or_none(
                self._shell(serial, "settings", "get", "global", "stay_on_while_plugged_in"),
                "stay_on_while_plugged_in")
            timeout = self._int_or_none(
                self._shell(serial, "settings", "get", "system", "screen_off_timeout"), "screen_off_timeout")
            override, proximity_state = self._read_proximity(serial)
            power = self._shell(serial, "dumpsys", "power")
        except _ReadError:
            raise
        except Exception as exc:  # noqa: BLE001 -- runner errors become a named read failure
            raise _ReadError("headset", f"{type(exc).__name__}: {exc}") from exc
        match = re.search(r"mWakefulness=(\w+)", power or "")
        return {
            "guardian_pause": guardian,
            "refresh_rate_property": refresh_prop,
            "stay_on_while_plugged_in": stay_on,
            "proximity_override": override,
            "proximity_state": proximity_state,
            "screen_off_timeout_ms": timeout,
            "awake": bool(match and match.group(1) == "Awake"),
        }

    def _wait_awake(self) -> bool:
        """Bounded poll of QuestService.power_status for mWakefulness=Awake.

        The bound is WAKE_READBACK_TIMEOUT_S plus the latency of the last call.
        """
        deadline = time.monotonic() + WAKE_READBACK_TIMEOUT_S
        while True:
            try:
                status = self._quest.power_status() or {}
            except Exception:  # noqa: BLE001 -- unreadable counts as not awake
                status = {}
            if status.get("status") == "ok" and str(status.get("wakefulness")) == "Awake":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(WAKE_POLL_INTERVAL_S)

    def _send(self, serial: str, *args: str) -> None:
        try:
            self._shell(serial, *args)
        except Exception as exc:  # noqa: BLE001
            raise _ReadError("headset", f"command failed ({' '.join(args[:3])}): {exc}") from exc

    def dialog_visible(self, serial: Optional[str] = None) -> bool:
        """Is the Guardian tracking dialog on screen (UIAutomator text)?"""
        serial = serial or self._serial()
        self._shell(serial, "rm", "-f", "/sdcard/window.xml")
        self._shell(serial, "uiautomator", "dump", "/sdcard/window.xml")
        xml = self._quest._runner.run(["adb", "-s", serial, "exec-out", "cat", "/sdcard/window.xml"]).stdout
        return any(text in (xml or "") for text in TRACKING_DIALOG_TEXTS)

    # -- prepare -------------------------------------------------------------

    def prepare(self, *, browser_reset_allowed: Optional[Callable[[], bool]] = None) -> PreparationResult:
        """Connect-time preparation (see :meth:`_prepare`).

        ``browser_reset_allowed`` (ledger (d)) is a LIVE
        check, called immediately before ``am force-stop``: the app's Connect
        passes ``lambda: not run_recording_in_progress(state)``. False, or a
        check that raises, skips the force-stop (``browser_reset`` status
        ``skipped``) without failing the preparation. ``None`` -- only direct
        callers with no app state (tests) -- sends the force-stop unchecked."""
        with self._lock:
            return self._prepare(browser_reset_allowed)

    def _prepare(self, browser_reset_allowed: Optional[Callable[[], bool]] = None) -> PreparationResult:
        """Connect-time preparation. Restores any leftover first, records what
        was found, applies, reads EVERY value back, and leaves the marker."""
        leftover: Optional[dict] = None
        try:
            if self.is_prepared():
                restored = self.restore("leftover")
                leftover = restored.to_dict()
                if not restored.ok:
                    return PreparationResult(
                        False, f"headset not prepared: {restored.failed_setting or 'leftover preparation'}",
                        failed_setting=restored.failed_setting,
                        detail="a leftover preparation could not be restored first: " + (restored.message or ""),
                        restored_leftover=leftover)
            serial = self._serial()
            found = self._read(serial)
            # Marker first: a crash or a partial apply must leave something to restore.
            marker_time = self._write_marker(found, serial)
            # Same wake as the flightdeck Wake button (QuestService.wake -> force_wake).
            woke = self._quest.wake()
            if (woke or {}).get("status") == "error":
                return PreparationResult(
                    False, "headset not prepared: awake", failed_setting="awake",
                    detail="the headset did not wake" + (
                        f" ({woke.get('message')})" if woke.get("message") else ""),
                    found=found, marker_time=marker_time, restored_leftover=leftover)
            self._send(serial, "settings", "put", "global", "stay_on_while_plugged_in",
                       str(PREPARED_SETTINGS["stay_on_while_plugged_in"]))
            self._send(serial, "am", "broadcast", "-a", PROXIMITY_ENABLE_ACTION)
            self._send(serial, "setprop", GUARDIAN_PAUSE_PROP, str(PREPARED_SETTINGS["guardian_pause"]))
            self._send(serial, "setprop", REFRESH_RATE_PROP, str(PREPARED_SETTINGS["refresh_rate_property"]))
            live = self._read(serial)
            readback = {k: live[k] for k in ("guardian_pause", "refresh_rate_property", "stay_on_while_plugged_in",
                                              "proximity_override", "awake")}
            # Wakefulness is read from the same source as GET /api/quest/power_status.
            readback["awake"] = self._wait_awake()
            for setting, expected in (*PREPARED_SETTINGS.items(), ("awake", True)):
                if readback[setting] != expected:
                    return PreparationResult(
                        False, f"headset not prepared: {setting}", failed_setting=setting,
                        detail=f"wrote {expected!r}, read back {readback[setting]!r}",
                        found=found, readback=readback, marker_time=marker_time,
                        restored_leftover=leftover)
            # Ledger (d) a fresh browser for every session -- one
            # force-stop at connect, before any page is launched.
            browser_reset = self._reset_browser(serial, browser_reset_allowed)
            # Full read-back passed: only now is the preparation "prepared".
            self._write_marker(found, serial, STATUS_PREPARED, marker_time)
            return PreparationResult(True, "headset prepared", found=found, readback=readback,
                                     marker_time=marker_time, restored_leftover=leftover,
                                     browser_reset=browser_reset)
        except _ReadError as exc:
            return PreparationResult(False, f"headset not prepared: {exc.setting}",
                                     failed_setting=exc.setting, detail=exc.detail,
                                     restored_leftover=leftover)
        except Exception as exc:  # noqa: BLE001 -- never raise into connect
            logger.warning("[quest-preparation] prepare failed: %s", exc, exc_info=True)
            return PreparationResult(False, "headset not prepared: unexpected error",
                                     detail=f"{type(exc).__name__}: {exc}", restored_leftover=leftover)

    def _reset_browser(self, serial: str, allowed: Optional[Callable[[], bool]] = None) -> dict:
        """Ledger (d) ``am force-stop com.oculus.browser`` ONCE at
        connect, so every session's first page launch is into a fresh
        browser (session 13f: a browser whose page loaded but never answered
        DevTools was cleared only by a force-stop). Sent through the
        service's logging runner (timestamped in the ADB command log) and
        logged here. Only at connect, which is refused while a protocol is
        active; never on verify, wake-and-verify or restore. That refusal
        runs seconds earlier and does not read the SD session, so ``allowed``
        (a live recording check) is evaluated HERE, immediately before the
        command: False or raising -> nothing is sent and the step is
        recorded as ``skipped`` with its reason. Not a
        preparation setting: a failed force-stop is recorded but does not
        fail the preparation (the entry's own one-time recovery still
        applies). Never raises."""
        at = self._clock()
        if allowed is not None:
            try:
                permitted = bool(allowed())
                reason = None if permitted else "a Run may be recording (SD session open or uncertain)"
            except Exception as exc:  # noqa: BLE001 -- cannot tell counts as recording
                permitted = False
                reason = f"the recording state could not be read ({type(exc).__name__}); treated as recording"
            if not permitted:
                message = f"headset browser NOT force-stopped: {reason}"
                logger.warning("[quest-preparation] browser force-stop skipped at %s: %s", at, reason)
                return {"step": "browser_force_stop", "at": at, "status": "skipped",
                        "reason": reason, "message": message}
        try:
            self._shell(serial, "am", "force-stop", BROWSER_PACKAGE)
            status, message = "ok", "headset browser force-stopped (fresh browser for this session)"
        except Exception as exc:  # noqa: BLE001 -- never raise into connect
            status, message = "error", f"headset browser force-stop failed: {type(exc).__name__}: {exc}"
        log = logger.info if status == "ok" else logger.warning
        log("[quest-preparation] %s at %s: %s", "browser force-stop", at, message)
        return {"step": "browser_force_stop", "at": at, "status": status, "message": message}

    # -- restore -------------------------------------------------------------

    def restore(self, reason: str) -> PreparationResult:
        with self._lock:
            return self._restore(reason)

    def _restore(self, reason: str) -> PreparationResult:
        """Write the declared normal values, read them back, remove the marker.
        Always writes (idempotent); on any disagreement the marker is kept so a
        later connect retries."""
        marker = self._read_marker()
        found = (marker or {}).get("found") or {}
        try:
            serial = self._serial()
            if marker and self._marker_is_foreign(marker, serial):
                return PreparationResult(
                    False, "headset not restored: a different headset/source was prepared",
                    failed_setting="different_headset",
                    detail=self._foreign_detail(marker, serial),
                    reason=reason, found=found)
            normal = QUEST_NORMAL_SETTINGS
            if marker and marker.get("status") == STATUS_PREPARED:
                # Restoring changes the headset: it is no longer "prepared" even
                # if a write or read-back below fails and the marker is kept.
                self._write_marker(found, serial, STATUS_APPLYING, marker.get("marker_time"))
            self._send(serial, "setprop", GUARDIAN_PAUSE_PROP, str(normal["guardian_pause"]))
            self._send(serial, "setprop", REFRESH_RATE_PROP, str(normal["refresh_rate_property"]))
            self._send(serial, "settings", "put", "global", "stay_on_while_plugged_in",
                       str(normal["stay_on_while_plugged_in"]))
            self._send(serial, "am", "broadcast", "-a", PROXIMITY_DISABLE_ACTION)
            self._send(serial, "settings", "put", "system", "screen_off_timeout",
                       str(normal["screen_off_timeout_ms"]))
            live = self._read(serial)
            readback = {k: live[k] for k in normal}
            for setting, expected in normal.items():
                if readback[setting] != expected:
                    return PreparationResult(
                        False, f"headset not restored: {setting}", failed_setting=setting,
                        detail=f"wrote {expected!r}, read back {readback[setting]!r}",
                        reason=reason, found=found, readback=readback)
            self._remove_marker()
            logger.info("[quest-preparation] restored (%s)", reason)
            return PreparationResult(True, "headset restored", reason=reason, found=found, readback=readback)
        except _ReadError as exc:
            return PreparationResult(False, f"headset not restored: {exc.setting}",
                                     failed_setting=exc.setting, detail=exc.detail, reason=reason, found=found)
        except Exception as exc:  # noqa: BLE001 -- shutdown/failure paths must not raise
            logger.warning("[quest-preparation] restore failed (%s): %s", reason, exc, exc_info=True)
            return PreparationResult(False, "headset not restored: unexpected error",
                                     detail=f"{type(exc).__name__}: {exc}", reason=reason, found=found)

    def restore_if_prepared(self, reason: str) -> PreparationResult:
        """Restore only when a preparation (marker) exists; otherwise a no-op,
        so a shutdown hook never forces values onto a headset never touched."""
        with self._lock:
            if not self.is_prepared():
                return PreparationResult(True, "nothing to restore: the headset was not prepared",
                                         reason=reason, skipped=True)
            return self.restore(reason)

    # -- verify --------------------------------------------------------------

    def verify(self) -> PreparationResult:
        with self._lock:
            return self._verify()

    def _verify(self) -> PreparationResult:
        """Marker status "prepared" + live read-back (Guardian paused, stay-on
        15, awake, proximity override on). Reads only: never applies, never
        restores. A tracking dialog that cannot be read does not block by itself."""
        marker = self._read_marker()
        if marker is None or marker.get("status") != STATUS_PREPARED:
            return PreparationResult(
                False, NOT_PREPARED_MESSAGE, failed_setting="not_prepared")
        found = marker.get("found") or {}
        try:
            serial = self._serial()
            if self._marker_is_foreign(marker, serial):
                return PreparationResult(
                    False, "headset not prepared: a different headset/source was prepared",
                    failed_setting="different_headset", detail=self._foreign_detail(marker, serial),
                    found=found, marker_time=marker.get("marker_time"))
            try:
                dialog_up = self.dialog_visible(serial)
            except Exception:  # noqa: BLE001 -- unreadable dump: diagnostic only (see record_block)
                dialog_up = False
            if dialog_up:
                return PreparationResult(False, TRACKING_MESSAGE_REASON, failed_setting="tracking_dialog",
                                         found=found, marker_time=marker.get("marker_time"))
            live = self._read(serial)
        except _ReadError as exc:
            return PreparationResult(False, f"headset not prepared: {exc.setting}",
                                     failed_setting=exc.setting, detail=exc.detail,
                                     found=found, marker_time=marker.get("marker_time"))
        except Exception as exc:  # noqa: BLE001
            return PreparationResult(False, "headset not prepared: unexpected error",
                                     detail=f"{type(exc).__name__}: {exc}", found=found,
                                     marker_time=marker.get("marker_time"))
        readback = {k: live[k] for k in ("guardian_pause", "stay_on_while_plugged_in",
                                          "proximity_override", "awake")}
        expected = {"guardian_pause": PREPARED_SETTINGS["guardian_pause"],
                    "stay_on_while_plugged_in": PREPARED_SETTINGS["stay_on_while_plugged_in"],
                    "awake": True,
                    "proximity_override": PREPARED_SETTINGS["proximity_override"]}
        for setting, want in expected.items():
            if readback[setting] != want:
                return PreparationResult(
                    False, f"headset not prepared: {setting}", failed_setting=setting,
                    detail=f"expected {want!r}, read {readback[setting]!r}",
                    found=found, readback=readback, marker_time=marker.get("marker_time"))
        return PreparationResult(True, "headset prepared", found=found, readback=readback,
                                 marker_time=marker.get("marker_time"))

    def wake_and_verify(self) -> PreparationResult:
        """Between Runs of a campaign: wake the headset, then run the SAME
        :meth:`verify` the Run start uses.

        Every physical Run ends with the display off by design, and the next
        Run's start needs the ``awake`` read-back. This sends the same wake
        Connect uses (``QuestService.wake`` -> ``force_wake``), waits for
        ``mWakefulness=Awake`` (bounded), then verifies. It never applies the
        preparation and never relaxes ``verify``: a wake that errors or does not
        take, or any setting that no longer reads back, is a not-ready result.
        """
        with self._lock:
            try:
                woke = self._quest.wake()
            except Exception as exc:  # noqa: BLE001 -- never raise into the campaign
                woke = {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
            if (woke or {}).get("status") == "error":
                return PreparationResult(
                    False, "headset not prepared: awake", failed_setting="awake",
                    detail="the headset did not wake between Runs" + (
                        f" ({woke.get('message')})" if woke.get("message") else ""))
            self._wait_awake()  # bounded; the verdict itself is verify's read-back
            return self._verify()

    # -- record --------------------------------------------------------------

    def record_block(self) -> dict:
        """The additive ``headset_preparation`` block for Arm / Run / headset
        check records. Live values plus what was found at preparation; the
        tracking fields are read with the proximity override active. Every
        field is read independently: one failed sub-read leaves that field
        ``None`` and is named in ``error``; the others are kept. Never raises."""
        marker = self._read_marker() or {}
        block: dict[str, Any] = {
            "prepared": bool(marker),
            "status": marker.get("status") or (STATUS_APPLYING if marker else None),
            "marker_time": marker.get("marker_time"),
            "found": marker.get("found"),
            "error": None,
            "dialog_result": None,
        }
        errors: list[str] = []
        try:
            serial = self._serial()
        except Exception as exc:  # noqa: BLE001
            block["error"] = (f"{exc.setting}: {exc.detail}" if isinstance(exc, _ReadError)
                              else f"{type(exc).__name__}: {exc}")
            return block
        live: dict = {}
        try:
            live = self._read(serial)
        except Exception as exc:  # noqa: BLE001
            errors.append("live settings: " + (f"{exc.setting}: {exc.detail}" if isinstance(exc, _ReadError)
                                               else f"{type(exc).__name__}: {exc}"))
        for key in ("guardian_pause", "refresh_rate_property", "stay_on_while_plugged_in", "proximity_override",
                    "proximity_state", "screen_off_timeout_ms", "awake"):
            block[key] = live.get(key)
        for key, reader in (("orientation_only_mode", self._read_orientation_only),
                            ("is_tracking_lost", self._read_tracking_lost),
                            ("build_fingerprint", self._read_build_fingerprint)):
            try:
                block[key] = reader(serial)
            except Exception as exc:  # noqa: BLE001
                block[key] = None
                errors.append(f"{key}: {type(exc).__name__}: {exc}")
        try:
            block["package_versions"] = self._read_package_versions(serial)
        except Exception as exc:  # noqa: BLE001
            block["package_versions"] = {name: None for name in FIRMWARE_PACKAGES}
            errors.append(f"package_versions: {type(exc).__name__}: {exc}")
        try:
            block["dialog_visible"] = self.dialog_visible(serial)
        except Exception as exc:  # noqa: BLE001
            block["dialog_visible"] = None
            block["dialog_result"] = "tracking_dialog_unreadable"
            block["dialog_detail"] = f"{type(exc).__name__}: {exc}"
        if errors:
            block["error"] = "; ".join(errors)
        return block

    def _read_build_fingerprint(self, serial: str) -> Optional[str]:
        """``ro.build.fingerprint`` (read-only); ``None`` when empty."""
        text = (self._shell(serial, "getprop", "ro.build.fingerprint") or "").strip()
        return text or None

    def _read_package_versions(self, serial: str) -> dict:
        """``versionName`` of the SystemUX, VrShell and Guardian packages
        (``dumpsys package``, read-only). A package that cannot be read is
        ``None`` -- recorded, never a gate."""
        versions: dict[str, Optional[str]] = {}
        for name, package in FIRMWARE_PACKAGES.items():
            try:
                out = self._shell(serial, "dumpsys", "package", package)
            except Exception:  # noqa: BLE001
                versions[name] = None
                continue
            match = re.search(r"versionName=(\S+)", out or "")
            versions[name] = match.group(1) if match else None
        return versions

    def _read_orientation_only(self, serial: str) -> Optional[bool]:
        out = self._shell(serial, "dumpsys", "tracking")
        match = re.search(r"Orientation Only Mode:\s*(true|false)", out or "")
        return None if not match else match.group(1) == "true"

    def _read_tracking_lost(self, serial: str) -> Optional[bool]:
        out = self._shell(serial, "dumpsys", "activity", "service", GUARDIAN_SERVICE)
        match = re.search(r'"?isTrackingLost"?:\s*(true|false)', out or "")
        return None if not match else match.group(1) == "true"
