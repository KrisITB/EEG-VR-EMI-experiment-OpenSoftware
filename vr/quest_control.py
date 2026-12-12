"""Quest/ADB control service and command-runner abstractions."""

from __future__ import annotations

import json
import logging
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional, Protocol, Sequence
from urllib.parse import urlsplit
from xml.etree import ElementTree

from PIL import Image

from eeg.contracts.scientific_design import REFRESH_RATES_HZ
from emulators.quest import SyntheticQuestDevTools, SyntheticQuestHeadset
from vr.backends import QuestAdbCommandConfig
from vr.browser_devtools import NEEDLE_RE, REQUIRED_ORIGIN, BrowserDevTools, DevToolsError
from vr.immersive_hardware_verification import (
    is_display_lit,
    is_white_scene,
)

logger = logging.getLogger("eeg.vr.quest")

SANDBOX_REFRESH_RATES = set(REFRESH_RATES_HZ)

# Serialize all real adb invocations. adb multiplexes concurrent commands over
# one transport, and a large binary transfer (exec-out screencap) interleaved
# with another command (e.g. a flightdeck dumpsys poll) can return a truncated
# or empty stream — which surfaced as "ADB screencap did not return a PNG image"
# once the flightdeck status polls were offloaded to threads and could run
# concurrently with immersive-entry screengrabs. One command at a time avoids it.
_ADB_LOCK = threading.Lock()

# Headset-side package(s) for Meta Quest Link / Air Link PC VR streaming. When
# one holds the immersive foreground the standalone Oculus Browser cannot
# surface. Force-stopping loses to the headset watchdog (it respawns while a Link
# host is present), so the reliable fix is to disable the package until re-enabled.
LINK_STREAMING_PACKAGE = "com.oculus.xrstreamingclient"
LINK_STREAMING_PACKAGES = (LINK_STREAMING_PACKAGE,)

# Where diagnostic screenshots from a failed verified immersive-entry attempt
# are saved (server data root, not the repo's own tree)..
VR_DIAGNOSTICS_DIR = Path("data") / "vr_diagnostics"

# Hardware session 4: every ADB command ANY QuestService method sends
# -- not just the hands-off immersive-entry sequence -- is appended (one
# line, ISO timestamp + command) to this file under the data root, so the
# can audit exactly what was sent to the real headset without
# re-running anything. Logged structurally at `_LoggingCommandRunner`, the
# one wrapper every `self._runner.run(...)` call in this file passes
# through (BLOCKER -- see that class's own
# docstring), plus the one raw `subprocess.run` in `screenshot_png` that
# bypasses `self._runner` for binary-safety reasons and logs itself.
VR_ADB_COMMAND_LOG_PATH = VR_DIAGNOSTICS_DIR / "adb_command_log.txt"

# (operator) the headset ALWAYS
# opens the app at this fixed origin -- part of the setup identity, never
# derived from whatever host port the app actually runs on. The USB reverse
# tunnel maps THIS headset-side port to wherever the app actually listens.
DEVTOOLS_FIXED_ORIGIN_PORT = 8000

# Default host-side port `adb forward` exposes the Oculus Browser's DevTools
# socket on. Overridable via EEG_VR_DEVTOOLS_PORT for a host where this is
# already in use.
DEFAULT_DEVTOOLS_HOST_PORT = 9333

# Fragments of a DevTools enter_immersive/xr_state error string that
# indicate a pending browser permission prompt (the per-origin WebXR
# "Allow... to open immersive experiences?" dialog --
# docs/coordination/hardware_session_4/EVIDENCE.md) rather than a genuine
# WebXR failure. Named stage `permission_prompt`.
_PERMISSION_PROMPT_ERROR_MARKERS = (
    "notallowederror",
    "permission",
    "not allowed",
    "sensitive action",
)


def immersive_entry_confirmed(result: Optional[dict]) -> bool:
    """The ONE definition of "the headset entered immersive mode": the result
    of ``enter_immersive_verified`` / ``launch_and_enter_immersive`` has
    ``status == "ok"`` AND ``stage == "verified"``. Used by the protocol
    conductor (per-Run entry) and by the Pre-run Headset immersive check, so
    the check passes if and only if the conductor would accept the entry."""
    result = result or {}
    return result.get("status") == "ok" and result.get("stage") == "verified"


#: Stages at which an entry attempt ended BEFORE the experiment page was
#: opened on the headset (nothing was launched, so a retry must launch it).
IMMERSIVE_PRE_OPEN_STAGES = frozenset({
    "device_not_found", "reverse_port_failed", "devtools_forward_failed",
    "display_not_established", "display_not_lit", "browser_launch_failed",
    "stale_page", "adb_missing", "adb_command_failed", "unexpected",
})


def immersive_entry_opened_page(result: Optional[dict]) -> bool:
    """Did this entry attempt get as far as opening the page? ``False`` only
    when it affirmatively stopped before the page launch (a stage in
    :data:`IMMERSIVE_PRE_OPEN_STAGES`) or raised (status ``error`` with no
    stage at all). The conductor relaunches the page on the next attempt
    exactly when this is ``False``; once the page has been opened, retries
    re-confirm that page instead of reloading it."""
    result = result or {}
    stage = result.get("stage")
    if stage is None:
        return result.get("status") != "error"
    return stage not in IMMERSIVE_PRE_OPEN_STAGES


# --- display establishment (after a wake, before the page is opened) -------
# ``Display{#0 state=ON size=10992x1920 ...}`` in ``dumpsys window`` is the
# PHYSICAL panel (#3/#100 are virtual displays).
_PHYSICAL_DISPLAY_RE = re.compile(r"Display\{#0 state=([A-Za-z_]+)")
#: ``State: HEADSET_MOUNTED`` in ``dumpsys vrpowermanager``.
_VR_POWER_STATE_RE = re.compile(r"^\s*State:\s*([A-Z_]+)\s*$", re.MULTILINE)
DISPLAY_ESTABLISH_TIMEOUT_S = 20.0
DISPLAY_ESTABLISH_POLL_INTERVAL_S = 1.0
#: Re-send the wake/proximity commands every this many polls while waiting.
DISPLAY_ESTABLISH_RESEND_EVERY_POLLS = 5


def parse_physical_display_state(dumpsys_window: str) -> Optional[str]:
    """``"ON"``/``"OFF"``/... for the built-in panel (Display #0), else ``None``."""
    match = _PHYSICAL_DISPLAY_RE.search(dumpsys_window or "")
    return match.group(1).upper() if match else None


def parse_vr_power_state(dumpsys_vrpowermanager: str) -> Optional[str]:
    """The vrpowermanager ``State:`` (``HEADSET_MOUNTED``, ``STANDBY``, ``WARM_UP``...), else ``None``."""
    match = _VR_POWER_STATE_RE.search(dumpsys_vrpowermanager or "")
    return match.group(1).upper() if match else None


def _looks_like_permission_prompt(error_text: Optional[str]) -> bool:
    lowered = str(error_text or "").lower()
    return any(marker in lowered for marker in _PERMISSION_PROMPT_ERROR_MARKERS)


#: Ledger: physical SD ``open_state`` values that are NOT "nothing is
#: recording". Every other value -- acknowledged open, an open whose outcome
#: is uncertain, an unconfirmed stop, an unknown close/release -- is treated
#: as recording, so the browser is never force-stopped on a guess.
_SD_NOT_RECORDING_STATES = frozenset({
    "inactive", "not_open", "released", "emulator", "closed_awaiting_sd", "start_failed_closed",
})

#: Error text of a DevTools page that was fetched but never answered (session
#: 13f); used only when a DevTools client returns no explicit ``unresponsive``
#: (both shipped clients do). only the transport failure session
#: 13f actually showed -- "did not reply" / "timed out" are too broad a guess.
_UNRESPONSIVE_PAGE_MARKERS = ("transport failed",)


def run_recording_in_progress(state: object) -> bool:
    """Ledger: is a Run recording (from its SD open to its SD close)?

    The app state's own signals, any one of which counts:

    * ``state.protocols.active_run`` is set -- ``ProtocolRunManager.start``
      sets it together with the physical SD open and clears it at stop;
    * ``state.protocol_conductor.is_running`` -- the Run's conductor is live
      (``AppState._protocol_active`` uses the same pair);
    * ``state.bfm.physical_sd_session["open_state"]`` is anything but a known
      not-recording state (an open or uncertain SD session).

    No state, or a signal that cannot be read, counts as recording: the caller
    then never force-stops the browser. Never raises."""
    if state is None:
        return True
    try:
        protocols = getattr(state, "protocols", None)
        if protocols is not None and getattr(protocols, "active_run", None) is not None:
            return True
        conductor = getattr(state, "protocol_conductor", None)
        if conductor is not None and conductor.is_running():
            return True
        board = getattr(state, "bfm", None)
        session = getattr(board, "physical_sd_session", None) if board is not None else None
        if isinstance(session, dict):
            open_state = str(session.get("open_state") or "inactive")
            if open_state not in _SD_NOT_RECORDING_STATES:
                return True
        return False
    except Exception:  # noqa: BLE001 -- unreadable state counts as recording
        logger.warning("[browser-recovery] could not read the recording state; treating it as recording",
                       exc_info=True)
        return True


def _scene_wait_unresponsive(scene_wait: dict) -> bool:
    """True when ``wait_for_scene`` saw a fetched page that never answered.

     (documented, no behaviour change) ``unresponsive`` reflects
    the LAST poll of the bounded scene wait only. A single transient DevTools
    transport error on that last poll (the page otherwise healthy but still
    loading) can therefore read as unresponsive and spend the one browser
    recovery once. That recovery is only ever offered by the headset response
    check, and only while :func:`run_recording_in_progress` is False -- never
    during a recording -- and it is single-shot (a second failure fails
    closed), so the worst case is one unnecessary browser restart before the
    check."""
    if "unresponsive" in scene_wait:
        return bool(scene_wait.get("unresponsive"))
    lowered = str(scene_wait.get("error") or "").lower()
    return any(marker in lowered for marker in _UNRESPONSIVE_PAGE_MARKERS)


def _rewrite_to_fixed_origin(url: str, port: int) -> str:
    """Return ``url`` with its scheme/host/port replaced by
    ``http://127.0.0.1:<port>`` (the headset always opens the app at
    the fixed origin, regardless of what host/port the caller's URL named)."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    return urlunsplit(("http", f"127.0.0.1:{int(port)}", parts.path, parts.query, parts.fragment))


def _select_fallback_vr_tab_needle(tabs: "list", *, vr_html_path: str = "/vr.html") -> Optional[str]:
    """when THIS attempt did not itself open the
    page (``url`` was None, or ``relaunch=False`` with no prior nonce'd
    launch -- the flight-deck button and a Quest-Link recovery retry are
    both this shape), there is no nonce to wait. sprint
    guidance: select the newest open tab whose URL starts with the fixed
    origin's ``/vr.html`` and derive a needle for the six-method DevTools
    API (which is needle/substring-based, not tab-id-based) from its own
    query string -- preferring ``_imm_nonce``, then ``session``, then any
    other alnum/dash/underscore query value already present in the URL, so
    the existing validated needle contract is never bypassed. ``tabs`` is
    assumed already ordered oldest-to-newest, matching DevTools' own
    ``/json/list`` order; the LAST matching tab is treated as newest.
    Returns ``None`` if no open tab matches or none of its query values are
    needle-shaped -- the caller then falls back to ``stale_page``."""
    from urllib.parse import parse_qsl, urlsplit

    prefix = f"{REQUIRED_ORIGIN}{vr_html_path}"
    candidate = None
    for tab in tabs:
        if getattr(tab, "url", "").startswith(prefix):
            candidate = tab
    if candidate is None:
        return None
    query_pairs = parse_qsl(urlsplit(candidate.url).query, keep_blank_values=True)
    query = dict(query_pairs)
    for preferred_key in ("_imm_nonce", "session"):
        value = query.get(preferred_key)
        if value and NEEDLE_RE.fullmatch(value):
            return value
    for _key, value in query_pairs:
        if value and NEEDLE_RE.fullmatch(value):
            return value
    return None


@dataclass
class PageImmersiveReport:
    """One self-report POSTed by the VR page itself (static/vr.html).

    This is the ONLY channel `enter_immersive_verified()` trusts to know
    whether a WebXR session actually started, what refresh rate the browser
    is actually running at, and where the page's own "Enter Immersive"
    button currently is on screen. Nothing here is inferred from ADB/dumpsys
    state, which can only see that a tap was *sent*, never that a WebXR
    session was *achieved*.
    """

    xr_session_state: Optional[str] = None  # "started" | "ended"
    refresh_rate_hz: Optional[float] = None  # browser-reported XRSession.frameRate
    button_rect: Optional[dict] = None  # {x, y, width, height, window_width, window_height} CSS px
    received_monotonic: float = 0.0
    #  ("preferably") echoed back from the launch
    # URL's own `_imm_nonce` query param, when the caller attached one for
    # this attempt -- lets the server require a report to name THIS attempt,
    # not just be freshly timestamped. None when no nonce was attached
    # (e.g. re-confirming an already-loaded page with no relaunch).
    attempt_nonce: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "xr_session_state": self.xr_session_state,
            "refresh_rate_hz": self.refresh_rate_hz,
            "button_rect": self.button_rect,
            "received_monotonic": self.received_monotonic,
            "attempt_nonce": self.attempt_nonce,
        }


def resolve_adb_executable() -> Optional[str]:
    """Resolve ADB from an explicit override, PATH, or known local SDK installs."""

    explicit = str(os.getenv("EEG_ADB_EXECUTABLE") or "").strip()
    if explicit:
        return str(Path(explicit).expanduser())

    on_path = shutil.which("adb")
    if on_path:
        return on_path

    executable_name = "adb.exe" if os.name == "nt" else "adb"
    candidates: list[Path] = []
    for variable in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        root = str(os.getenv(variable) or "").strip()
        if root:
            candidates.append(Path(root) / "platform-tools" / executable_name)
    if os.name == "nt":
        program_files = str(os.getenv("ProgramFiles") or r"C:\Program Files").strip()
        candidates.extend(
            [
                Path(program_files) / "Meta Quest Developer Hub" / "resources" / "bin" / "adb.exe",
                Path(program_files) / "Oculus Developer Hub" / "resources" / "bin" / "adb.exe",
            ]
        )
    return next((str(path) for path in candidates if path.is_file()), None)


def _strip_dict(value: object) -> dict:
    """Return a shallow copy of ``value`` without large/nested emulator blocks."""
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if k != "emulator"}


def _with_query_param(url: str, key: str, value: str) -> str:
    """Return ``url`` with ``key=value`` appended to its query string
("preferably" nonce). Used to embed a per-attempt nonce in
    the launch URL for ``static/vr.html`` to echo back on every page report."""
    from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

    parts = urlsplit(url)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    query_pairs.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), parts.fragment))

@dataclass(frozen=True)
class CommandResult:
    """
    Result of a command execution.

    Attributes
    ----------
    stdout : str
        The standard output of the command.
    stderr : str
        The standard error of the command.
    """
    stdout: str
    stderr: str

class CommandRunner(Protocol):
    """Interface for side-effecting shell commands."""

    def run(self, args: Sequence[str]) -> CommandResult:
        """
        Execute a shell command.

        Parameters
        ----------
        args : Sequence[str]
            The command and its arguments.

        Returns
        -------
        CommandResult
            The result of the execution.
        """
        ...

class SubprocessCommandRunner:
    """CommandRunner backed by subprocess.run."""

    def __init__(self, timeout_s: float = 30.0, *, adb_executable: Optional[str] = None) -> None:
        """
        Initialize the subprocess runner.

        Parameters
        ----------
        timeout_s : float
            Maximum execution time for a command in seconds.
        """
        self.timeout_s = timeout_s
        self.adb_executable = adb_executable or resolve_adb_executable()

    def run(self, args: Sequence[str], *, timeout_s: Optional[float] = None) -> CommandResult:
        """
        Execute a command using the local subprocess module.

        Parameters
        ----------
        args: Sequence[str]
            The command and its arguments.
        timeout_s: float, optional
            Per-call timeout in seconds (the headset health capture
            passes 5 s). ``None`` keeps the runner's own ``self.timeout_s``
            (30 s by default), so every existing call is unchanged.

        Returns
        -------
        CommandResult
            The standard output and error.

        Raises
        ------
        RuntimeError
            If the command times out.
        """
        invocation = [str(part) for part in args]
        if invocation and invocation[0] == "adb" and self.adb_executable:
            invocation[0] = self.adb_executable
        effective_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        try:
            with _ADB_LOCK:
                result = subprocess.run(
                    invocation,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=effective_timeout,
                )
            return CommandResult(stdout=result.stdout, stderr=result.stderr)
        except subprocess.TimeoutExpired as exc:
            command = " ".join(invocation[:8])
            raise RuntimeError(f"Command timed out after {effective_timeout:g}s: {command}") from exc

# fixed synthetic responses for the headset health capture, shaped
# like real Android ``dumpsys battery`` / ``dumpsys thermalservice`` output.
SYNTHETIC_DUMPSYS_BATTERY = (
    "Current Battery Service state:\n"
    "  AC powered: false\n"
    "  USB powered: true\n"
    "  Wireless powered: false\n"
    "  Max charging current: 500000\n"
    "  Max charging voltage: 5000000\n"
    "  Charge counter: 2900000\n"
    "  status: 2\n"
    "  health: 2\n"
    "  present: true\n"
    "  level: 87\n"
    "  scale: 100\n"
    "  voltage: 4123\n"
    "  temperature: 291\n"
    "  technology: Li-ion\n"
)
SYNTHETIC_DUMPSYS_THERMALSERVICE = (
    "IsStatusOverride: false\n"
    "ThermalEventListeners:\n"
    "\tcallbacks: 1\n"
    "ThermalStatusListeners:\n"
    "\tcallbacks: 1\n"
    "Thermal Status: 0\n"
    "Cached temperatures:\n"
    "\tTemperature{mValue=36.2, mType=0, mName=cpu0, mStatus=0}\n"
    "HAL Ready: true\n"
    "HAL connection:\n"
    "\tThermalHAL 2.0 connected: yes\n"
    "Current temperatures from HAL:\n"
    "\tTemperature{mValue=36.8, mType=0, mName=cpu0, mStatus=0}\n"
    "\tTemperature{mValue=29.1, mType=2, mName=battery, mStatus=0}\n"
    "\tTemperature{mValue=32.4, mType=3, mName=skin, mStatus=0}\n"
    "Current cooling devices from HAL:\n"
    "\tCoolingDevice{mValue=0, mType=0, mName=fan}\n"
)


class SyntheticAdbRunner:
    """CommandRunner that intercepts ADB commands and routes them to a synthetic headset state."""

    def __init__(self, headset: SyntheticQuestHeadset) -> None:
        self.headset = headset
        self._window_xml = self._guardian_xml()

    def _guardian_xml(self) -> str:
        if not self.headset.dialog_up():
            return '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?><hierarchy rotation="0"><node text="" /></hierarchy>'
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>'
            '<hierarchy rotation="0"><node text="Continue without tracking" bounds="[200,400][300,500]" /></hierarchy>'
        )

    def run(self, args: Sequence[str], *, timeout_s: Optional[float] = None) -> CommandResult:
        # ``timeout_s`` is accepted for parity with SubprocessCommandRunner
        # (passes a 5 s per-call timeout); the synthetic headset
        # answers instantly, so it is not used here.
        arg_list = [str(part) for part in args]
        cmd = " ".join(arg_list)
        stdout = ""
        stderr = ""

        if "get-state" in cmd:
            # 51-VR: failure shape 1 -- `adb get-state` raising/erroring. A
            # real `adb get-state` against an unreachable device exits
            # non-zero, which SubprocessCommandRunner turns into
            # subprocess.CalledProcessError; mirror that here so
            # QuestService.adb_get_state's except clause is exercised the
            # same way against the emulator as against real ADB.
            if self.headset.link_fault == "get_state_error":
                raise subprocess.CalledProcessError(
                    1, arg_list, output="", stderr="error: no devices/emulators found (synthetic link fault)"
                )
            stdout = "device\n" if self.headset.enabled else "unknown\n"
        elif "devices -l" in cmd:
            # 51-VR: failure shape 2 -- `adb devices -l` returns no rows
            # while the daemon itself is still up.
            if self.headset.link_fault == "empty_devices":
                stdout = "List of devices attached\n"
            else:
                stdout = f"List of devices attached\n{self.headset.serial} device product:quest2_emulator model:Quest_2_Emulator transport:synthetic\n"
        elif "kill-server" in cmd:
            pass
        elif "start-server" in cmd:
            stdout = "* daemon not running; starting now at tcp:5037\n* daemon started successfully"
        elif "disconnect" in cmd:
            stdout = "disconnected everything"
        elif "reverse" in cmd:
            stdout = "123"
        elif "dumpsys power" in cmd:
            stay_on = "true" if self.headset.stay_on else "false"
            holding_display = "true" if self.headset.wakefulness == "Awake" else "false"
            stdout = (
                f"mWakefulness={self.headset.wakefulness}\n"
                f"mStayOn={stay_on}\n"
                f"mHoldingDisplaySuspendBlocker={holding_display}\n"
                f"mHoldingWakeLockSuspendBlocker={stay_on}\n"
            )
        elif "getprop ro.build.fingerprint" in cmd:
            value = self.headset.build_fingerprint
            stdout = "\n" if value is None else f"{value}\n"
        elif "dumpsys package " in cmd:
            package = arg_list[-1].strip("'\" ")
            version = (self.headset.package_versions or {}).get(package)
            if version is not None:
                stdout = f"Packages:\n  Package [{package}] (abc123):\n    versionCode=1 minSdk=29\n    versionName={version}\n"
        elif "getprop debug.oculus.guardian_pause" in cmd:
            value = self.headset.guardian_pause
            stdout = "\n" if value is None else f"{value}\n"
        elif "setprop debug.oculus.guardian_pause" in cmd:
            # A real ``setprop NAME ''`` is refused (usage error); mirror it.
            if arg_list[-1] == "debug.oculus.guardian_pause" or not arg_list[-1].strip("'\" "):
                raise subprocess.CalledProcessError(1, arg_list, output="", stderr="usage: setprop NAME VALUE")
            if self.headset.readback_fault != "guardian_pause":
                try:
                    self.headset.guardian_pause = int(arg_list[-1])
                except (TypeError, ValueError):
                    pass
        elif "com.oculus.vrpowermanager.automation_disable" in cmd:
            if self.headset.readback_fault != "proximity_override":
                self.headset.proximity_override = False
                self.headset.proximity_closed = False
        elif "dumpsys vrpowermanager" in cmd:
            state = "CLOSE" if self.headset.proximity_override else "DISABLED"
            stdout = f"Virtual proximity state: {state}\n"
            if self.headset.display_signals_readable:
                stdout += f"State: {self.headset.physical_panel_state()[1]}\n"
        elif "dumpsys window" in cmd:
            if self.headset.display_signals_readable:
                panel = self.headset.physical_panel_state(consume=True)[0]
                # Display ids as the device prints them (virtual display, then the built-in panel).
                virtual_id, panel_id = "#100", "#0"
                stdout = (
                    "WINDOW MANAGER ANIMATOR STATE (dumpsys window animator)\n"
                    f"    Display{{{virtual_id} state=OFF size=3664x1920 ROTATION_0}}:\n"
                    f"    Display{{{panel_id} state={panel} size=10992x1920 ROTATION_0}}:\n"
                )
        elif "dumpsys tracking" in cmd:
            stdout = f" * Orientation Only Mode: {'true' if self.headset.tracking_lost else 'false'}\n"
        elif "dumpsys activity service com.oculus.guardian" in cmd:
            lost = "true" if self.headset.tracking_lost else "false"
            stdout = f'      "isTrackingLost": {lost}\n'
        elif "settings get system screen_off_timeout" in cmd:
            value = self.headset.screen_off_timeout_ms
            stdout = "null\n" if value is None else f"{value}\n"
        elif "settings get global stay_on_while_plugged_in" in cmd:
            value = self.headset.stay_on_while_plugged_in
            stdout = "null\n" if value is None else f"{value}\n"
        elif "settings delete system screen_off_timeout" in cmd:
            self.headset.screen_off_timeout_ms = None
        elif "settings delete global stay_on_while_plugged_in" in cmd:
            self.headset.stay_on_while_plugged_in = None
            self.headset.stay_on = False
        elif "settings put global stay_on_while_plugged_in" in cmd:
            if self.headset.readback_fault != "stay_on_while_plugged_in":
                try:
                    self.headset.stay_on_while_plugged_in = int(arg_list[-1])
                    self.headset.stay_on = self.headset.stay_on_while_plugged_in != 0
                except (TypeError, ValueError):
                    pass
        elif "setprop debug.oculus.refreshRate" in cmd:
            try:
                value = int(arg_list[-1])
            except (TypeError, ValueError):
                value = None
            if value == 0:
                # 0 releases the property (the page's own request
                # governs); it is not a 0 Hz rate.
                self.headset.refresh_property_hz = 0
            elif value is not None:
                self.headset.refresh_rate_hz = value
                self.headset.synthetic_active_rate_hz = value
                self.headset.refresh_property_hz = value
        elif "getprop debug.oculus.refreshRate" in cmd:
            prop = self.headset.refresh_property_hz
            stdout = f"{self.headset.refresh_rate_hz if prop is None else prop}\n"
        elif "dumpsys display" in cmd:
            stdout = f"mPhysicalDisplayInfo=PhysicalDisplayInfo{{1920 x 1080, {float(self.headset.synthetic_active_rate_hz)} fps, mRefreshRate={float(self.headset.synthetic_active_rate_hz)}, density 1.0, 1920.0 x 1080.0 dpi, secure true, appVsyncOffset 0, bufferDeadline 0}}"
        elif "settings get system screen_brightness_mode" in cmd:
            stdout = "0\n"
        elif "settings get system screen_brightness_for_vr" in cmd:
            val = int(round(self.headset.brightness_percent * 255 / 100))
            stdout = f"{val}\n"
        elif "settings get system screen_brightness" in cmd:
            val = int(round(self.headset.brightness_percent * 255 / 100))
            stdout = f"{val}\n"
        elif "settings put system screen_brightness_mode" in cmd:
            pass
        elif "settings put system screen_brightness_for_vr" in cmd:
            try:
                val = int(arg_list[-1])
                self.headset.brightness_percent = max(1, min(100, int(round(val * 100 / 255))))
            except (TypeError, ValueError):
                pass
        elif "settings put system screen_brightness" in cmd:
            try:
                val = int(arg_list[-1])
                self.headset.brightness_percent = max(1, min(100, int(round(val * 100 / 255))))
            except (TypeError, ValueError):
                pass
        elif "svc power stayon true" in cmd:
            self.headset.stay_on = True
            self.headset.stay_on_while_plugged_in = 7
            self.headset.wakefulness = "Awake"
        elif "svc power stayon false" in cmd:
            self.headset.stay_on = False
            self.headset.stay_on_while_plugged_in = 0
        elif "settings put system screen_off_timeout" in cmd:
            try:
                if self.headset.readback_fault != "screen_off_timeout":
                    self.headset.screen_off_timeout_ms = int(str(arg_list[-1]).strip())
            except ValueError:
                pass
            # Legacy coupling kept for the two values the app itself writes.
            if str(arg_list[-1]).strip() == "86400000":
                self.headset.stay_on = True
            elif str(arg_list[-1]).strip() == "15000":
                self.headset.stay_on = False
        elif "com.oculus.vrpowermanager.prox_close" in cmd:
            if self.headset.readback_fault != "proximity_override":
                self.headset.proximity_override = True
            self.headset.proximity_closed = True
            self.headset.wakefulness = "Awake"
        elif "com.oculus.vrpowermanager.prox_open" in cmd:
            self.headset.proximity_closed = False
        elif "KEYCODE_SLEEP" in cmd or "input keyevent 223" in cmd:
            self.headset.wakefulness = "Asleep"
            self.headset.immersive = False
            self.headset.stay_on = False
        elif "input keyevent 26" in cmd:
            self.headset.wakefulness = "Asleep" if self.headset.wakefulness == "Awake" else "Awake"
            self.headset.stay_on = False
        elif "input keyevent 224" in cmd or "KEYCODE_WAKEUP" in cmd:
            self.headset.wakefulness = "Awake"
        elif "am force-stop com.oculus.browser" in cmd:
            self.headset.browser_force_stopped()
        elif "am start" in cmd and "com.oculus.browser" in cmd:
            self.headset.browser_running = True
            self.headset.wakefulness = "Awake"
            # Hardware session 4 item 1: `browser_navigation_stuck` simulates
            # the overnight failure -- the intent is accepted (browser stays
            # running/awake) but the tab does not actually navigate, so
            # `current_url` (and therefore `dumpsys activity activities`'s
            # `dat=` below) keeps reporting the OLD URL.
            if "-d" in arg_list and not self.headset.browser_navigation_stuck:
                try:
                    url = arg_list[arg_list.index("-d") + 1].strip("'\"")
                    self.headset.current_url = url
                    self.headset._ingest_launch_url(url)
                except (IndexError, ValueError):
                    pass
            stdout = "Starting: Intent { act=android.intent.action.VIEW cat=[android.intent.category.BROWSABLE] cmp=com.oculus.browser/com.oculus.browser.OculusLauncherActivity }\n"
        elif "pm disable-user" in cmd and LINK_STREAMING_PACKAGE in cmd:
            self._link_streaming_disabled = True
            stdout = f"Package {LINK_STREAMING_PACKAGE} new state: disabled-user\n"
        elif "pm enable" in cmd and LINK_STREAMING_PACKAGE in cmd:
            self._link_streaming_disabled = False
            stdout = f"Package {LINK_STREAMING_PACKAGE} new state: enabled\n"
        elif "pm list packages -d" in cmd:
            stdout = f"package:{LINK_STREAMING_PACKAGE}\n" if getattr(self, "_link_streaming_disabled", False) else ""
        elif "pm list packages" in cmd:
            stdout = f"package:com.oculus.browser\npackage:com.oculus.home\npackage:{LINK_STREAMING_PACKAGE}\n"
        elif cmd.rstrip().endswith("ps -A") or " ps -A" in cmd:
            stdout = "USER PID NAME\nu0_a41 4242 com.oculus.browser\nu0_a32 5001 com.oculus.home\n"
        elif "input tap" in cmd:
            if self.headset.dialog_up():
                self.headset.guardian_visible = False
                self.headset.tracking_lost = False
            if self.headset.browser_running and self.headset.wakefulness == "Awake":
                self.headset.immersive = True
            pass
        elif "dumpsys vrfocus" in cmd:
            visible = self.headset.immersive and self.headset.browser_running and self.headset.wakefulness == "Awake"
            browser = "Process: com.oculus.browser UID: 10041, PID: 4242"
            stdout = (
                f"Window Focus: {'com.oculus.browser' if self.headset.browser_running else 'com.oculus.home'}\n"
                f"Top Activity: {'com.oculus.browser' if self.headset.browser_running else 'com.oculus.home'}\n"
                f"Immersive App: {browser if self.headset.immersive else '--'}\n"
                f"Clients currently rendering: {browser if visible else '--'}\n"
            )
        elif "dumpsys activity activities" in cmd:
            if self.headset.browser_running:
                stdout = (
                    "  mResumedActivity: ActivityRecord{... com.oculus.browser/.OculusLauncherActivity t...}\n"
                    "    Task{... A=10041:com.oculus.browser U=0 visible=false mode=multi-window}\n"
                    "      * Hist #0: ActivityRecord{... com.oculus.browser/.OculusLauncherActivity}\n"
                    f"           Intent {{ act=android.intent.action.VIEW dat={self.headset.current_url or ''} "
                    "cmp=com.oculus.browser/.OculusLauncherActivity }\n"
                )
            else:
                stdout = "  mResumedActivity: ActivityRecord{... com.oculus.home/.MainActivity t...}\n"
        elif "dumpsys SurfaceFlinger" in cmd:
            if self.headset.immersive and self.headset.browser_running and self.headset.wakefulness == "Awake":
                stdout = "com.oculus.browser\n"
            else:
                stdout = "com.oculus.home\n"
        elif "uiautomator dump" in cmd:
            self._window_xml = self._guardian_xml()
            stdout = "UI hierarchy dumped to: /sdcard/window.xml\n"
        elif "cat /sdcard/window.xml" in cmd:
            stdout = self._window_xml
        elif "dumpsys battery" in cmd:
            # fixed, plausible Quest 2 output (read-only; no state).
            stdout = SYNTHETIC_DUMPSYS_BATTERY
        elif "dumpsys thermalservice" in cmd:
            stdout = SYNTHETIC_DUMPSYS_THERMALSERVICE

        return CommandResult(stdout=stdout, stderr=stderr)


class _LoggingCommandRunner:
    """Wraps any ``CommandRunner`` so EVERY command sent through it is
    appended, with an ISO timestamp, to the ADB command log (hardware
    session 4;, BLOCKER).

    logging only at individual call sites
    (``QuestService._run_logged``, used by just the three new item-1
    methods) missed every OTHER path that also calls ``self._runner.run``
    directly -- ``_adb_device``, ``vr_focus_status``, ``continue_without_
    tracking``, ``disable_link_streaming``, and more (a reproduction with
    ``browser_navigation_stuck=True`` showed no ``am start`` line in the
    log at all). Per-call-site logging can always be bypassed by a new or
    existing call site that calls ``self._runner.run`` without going
    through the helper -- exactly what happened here.

    The structural fix: wrap the runner itself, once, at the ONE place
    ``QuestService`` obtains it (``__init__`` and ``set_emulator``, which
    is the only other place ``self._runner`` is (re)assigned). Every
    command any method sends, from any call site, present or future, goes
    through ``self._runner.run(...)`` and is therefore logged here --
    there is no `self._runner.run` call that can skip this wrapper, because
    there is no unwrapped runner left to call.
    """

    def __init__(self, inner: "CommandRunner", log_fn) -> None:
        self._inner = inner
        self._log_fn = log_fn

    def run(self, args: Sequence[str], *, timeout_s: Optional[float] = None) -> CommandResult:
        self._log_fn(args)
        if timeout_s is None:
            return self._inner.run(args)
        # forward a per-call timeout only when one is given, so an
        # inner runner without the keyword keeps working for every other call.
        return self._inner.run(args, timeout_s=timeout_s)


class QuestService:
    """Quest/ADB operations kept out of request handlers."""

    def __init__(
        self,
        runner: CommandRunner,
        adb_command_config: Optional[QuestAdbCommandConfig] = None,
        *,
        devtools_client_factory: Optional[
            "Callable[[QuestService, str, int], BrowserDevTools]"
        ] = None,
    ) -> None:
        """
        Initialize the QuestService.

        Parameters
        ----------
        runner : CommandRunner
            The command runner strategy (e.g., subprocess).
        devtools_client_factory : callable, optional
            ``(service, serial, port) -> BrowserDevTools``. Overridable so
            tests can substitute a fake DevTools transport while keeping the
            real (or emulator) ``CommandRunner`` for ADB actions. Defaults
            to the real ``BrowserDevTools`` (real HTTP/WebSocket transport).
        """
        self._real_runner = runner
        self._preparation: Optional[Any] = None
        self.adb_command_config = adb_command_config or QuestAdbCommandConfig.from_env()
        self.emulator = SyntheticQuestHeadset()
        self._emulator_runner = SyntheticAdbRunner(self.emulator)
        # Hardware session 4 item 1: `self._runner`
        # is ALWAYS the logging wrapper, never a bare runner -- see
        # `_LoggingCommandRunner`'s own docstring for why this is the single
        # choke point every ADB command passes through, structurally.
        self._runner: CommandRunner = _LoggingCommandRunner(self._real_runner, self._log_adb_command)
        self._bound_real_serial: Optional[str] = None
        # the VR page's own self-report (session state
        # browser-reported refresh rate, immersive-button screen position).
        self._page_report: Optional[PageImmersiveReport] = None
        self._xr_session_event: Optional[dict] = None
        # The page-load identity (the ``_imm_nonce`` in the URL) of the page
        # this Run's entry opened and confirmed in the browser; a retry of
        # the same entry accepts a page report naming it, and nothing else.
        self._entry_page_nonce: Optional[str] = None
        # (calibration/refresh-rate driver parity) the DevTools
        # needle of the CURRENT verified immersive session, recorded when
        # `enter_immersive_verified` returns "ok" so a standalone caller
        # (e.g. the calibration transition driver) can drive
        # `set_page_refresh_rate` against that same tab without having to
        # already know its nonce. Cleared on a new attempt starting, on a
        # failed attempt, and whenever power defaults are restored -- never
        # left pointing at a tab that is no longer known-good.
        self._immersive_needle: Optional[str] = None
        # Panel establishment from the current Run entry (set by
        # enter_immersive_verified; a panel read that is not ON after entry
        # downgrades it so a retry can never rely on a stale "ready").
        self._entry_display_establishment: Optional[dict] = None
        self._devtools_client_factory = devtools_client_factory or (
            lambda service, serial, port: SyntheticQuestDevTools(
                service.emulator, service.record_page_report
            )
            if service.is_emulator_enabled
            else BrowserDevTools(
                # `service._runner` (not `_real_runner`): the currently-active
                # ADB command runner, so a DevTools client honors emulator
                # mode exactly like every other QuestService action.
                runner=service._runner, serial=serial, port=port, log_fn=service._log_adb_command,
            )
        )


    @property
    def preparation(self) -> Any:
        """The one :class:`vr.quest_preparation.QuestPreparation` for this
        service (prepare at connect, verify, restore on every exit path)."""
        if self._preparation is None:
            from vr.quest_preparation import QuestPreparation

            self._preparation = QuestPreparation(self)
        return self._preparation

    @preparation.setter
    def preparation(self, value: Any) -> None:
        self._preparation = value

    @property
    def is_emulator_enabled(self) -> bool:
        """
        Check if the headset emulator is enabled.

        Returns
        -------
        bool
            True if emulated mode is active.
        """
        return self.emulator.enabled

    def set_emulator(self, enabled: bool) -> dict:
        """
        Enable or disable the headset emulator.

        Parameters
        ----------
        enabled : bool
            The desired emulation state.

        Returns
        -------
        dict
            The updated emulator status.
        """
        if enabled:
            self.clear_experiment1_usb_target()
        status = self.emulator.set_enabled(enabled)
        inner = self._emulator_runner if enabled else self._real_runner
        self._runner = _LoggingCommandRunner(inner, self._log_adb_command)
        return status

    @property
    def bound_real_serial(self) -> Optional[str]:
        """Return the server-owned serial bound by an active Real selection."""

        return self._bound_real_serial

    def bind_experiment1_usb_target(self, serial: str) -> None:
        """Bind the uniquely resolved USB Quest 2 serial for Real commands."""

        value = str(serial or "").strip()
        if not value or ":" in value:
            raise ValueError("Experiment-1 Real target must be a USB-style ADB serial")
        self._bound_real_serial = value

    def clear_experiment1_usb_target(self) -> None:
        """Release the server-owned Real Quest command target."""

        self._bound_real_serial = None

    def emulator_status(self) -> dict:
        """
        Get the current configuration of the emulator.

        Returns
        -------
        dict
            A status snapshot of the emulator.
        """
        return self.emulator.status()

    def _emulator_marker(self, data: dict) -> dict:
        if not self.is_emulator_enabled:
            return data
        return self.emulator.with_marker(data)

    def emulator_recording_metadata(self) -> dict:
        """
        Get metadata about an active simulated screen recording.

        Returns
        -------
        dict
            The recording metadata.
        """
        return self.emulator.recording_metadata()

    def inject_emulator_link_fault(self, fault: Optional[str]) -> dict:
        """
        Arm or clear (``fault=None``) a synthetic VR transport link fault.

        Test-only surface for 51-VR: lets the emulator exercise the two
        real-hardware failure shapes ``vr.link_loss_detector.VrLinkLossDetector``
        must tell apart, without a physical Quest.

        Raises
        ------
        RuntimeError
            If the emulator is not enabled. Arming a fault that has no
            observable effect (the real runner is what's actually in use)
            would let a caller believe a fault was injected against the
            session in progress when it silently was not -- exactly the
            "requested vs. achieved" mismatch this role exists to prevent.
            Callers must select the emulator (`set_emulator(True)`) first.

        Returns
        -------
        dict
            The updated emulator status.
        """
        if not self.is_emulator_enabled:
            raise RuntimeError(
                "Cannot inject a VR link fault: the emulator is not enabled, "
                "so the fault would have no effect on the active (real) transport."
            )
        return self.emulator.inject_link_fault(fault)

    def update_emulator_condition(
        self,
        *,
        visual_state: Optional[str] = None,
        rate_hz: Optional[int] = None,
    ) -> Optional[dict]:
        """
        Update the visual state or refresh rate on the emulator.

        Parameters
        ----------
        visual_state : Optional[str], optional
            The visual condition (color or noise).
        rate_hz : Optional[int], optional
            The refresh rate in Hz.

        Returns
        -------
        Optional[dict]
            The updated emulator status, if enabled.
        """
        return self.emulator.set_condition(visual_state=visual_state, rate_hz=rate_hz)

    def emulator_protocol_condition_ack(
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
        """
        Acknowledge a protocol condition change in the emulator.

        Parameters
        ----------
        run_id : str
            The protocol run ID.
        session_id : Optional[str]
            The VR session ID.
        hypothesis_name : Optional[str]
            The active hypothesis name.
        condition_id : str
            The condition ID.
        sequence_index : int
            The sequence index.
        condition : dict
            The condition configuration.

        Returns
        -------
        Optional[dict]
            The acknowledgement receipt if the emulator is enabled.
        """
        return self.emulator.protocol_condition_ack(
            run_id=run_id,
            session_id=session_id,
            hypothesis_name=hypothesis_name,
            condition_id=condition_id,
            sequence_index=sequence_index,
            condition=condition,
            apply_rate=apply_rate,
        )

    def emulator_apply_evidence_overlay(
        self,
        *,
        visible: bool,
        run_id: str,
        session_id: Optional[str] = None,
        ack_condition_id: Optional[str] = None,
        sequence_index: Optional[int] = None,
    ) -> Optional[dict]:
        """Show or hide the emulator's evidence panel; a numbered hide returns its ACK (G6)."""

        return self.emulator.apply_evidence_overlay(
            visible=visible, run_id=run_id, session_id=session_id,
            ack_condition_id=ack_condition_id, sequence_index=sequence_index,
        )

    def _adb_raw(self, args: Sequence[str]) -> CommandResult:
        """
        Execute a raw ADB command.

        Parameters
        ----------
        args : Sequence[str]
            The arguments to pass to the adb executable.

        Returns
        -------
        CommandResult
            The result of the ADB command execution.
        """
        return self._runner.run(["adb", *args])

    def _log_adb_command(self, args: Sequence[str]) -> None:
        """Append one timestamped line to :data:`VR_ADB_COMMAND_LOG_PATH`
        for ``args``. Best-effort: a logging failure must never break the
        ADB command it is trying to record."""
        try:
            VR_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(timezone.utc).isoformat()
            rendered = " ".join(shlex.quote(str(a)) for a in args)
            with open(VR_ADB_COMMAND_LOG_PATH, "a", encoding="utf-8") as handle:
                handle.write(f"{timestamp} {rendered}\n")
        except Exception:
            logger.warning("Could not append to ADB command log", exc_info=True)

    def _authorized_device(self) -> Optional[dict]:
        """
        Resolve the currently bound Experiment-1 command device.

        Returns
        -------
        Optional[dict]
            The device dictionary if an authorized device is found, else None.
        """
        status = self.adb_status()
        devices = status.get("devices", [])
        if self.is_emulator_enabled:
            return next(
                (device for device in devices if device.get("state") == "device"),
                None,
            )

        target = self.resolve_experiment1_usb_target(status)
        serial = target.get("serial") if target.get("ready") is True else None
        if not serial or serial != self._bound_real_serial:
            return None
        return next(
            (device for device in devices if str(device.get("serial") or "") == serial),
            None,
        )

    @staticmethod
    def _adb_detail_metadata(details: object) -> dict[str, str]:
        """Parse whitespace-delimited ``adb devices -l`` key/value details."""

        metadata: dict[str, str] = {}
        for token in str(details or "").split():
            if ":" not in token:
                continue
            key, value = token.split(":", 1)
            if key and value:
                metadata[key.casefold()] = value
        return metadata

    @classmethod
    def _resolve_experiment1_usb_target_from_devices(cls, devices: object) -> dict:
        """Classify one deterministic USB Quest 2 target from parsed ADB rows."""

        rows = devices if isinstance(devices, list) else []
        candidates: list[str] = []
        diagnostics: list[dict[str, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            serial = str(item.get("serial") or "").strip()
            state = str(item.get("state") or "").strip()
            metadata = cls._adb_detail_metadata(item.get("details"))
            quest_2 = (
                metadata.get("product", "").casefold() == "hollywood"
                and metadata.get("model", "").casefold() == "quest_2"
            )
            if state != "device":
                classification = "not_authorized" if state == "unauthorized" else "not_ready"
            elif ":" in serial:
                classification = "wireless_transport"
            elif not quest_2:
                classification = "usb_non_quest_2"
            else:
                classification = "valid_usb_quest_2"
                candidates.append(serial)
            diagnostics.append(
                {
                    "serial": serial,
                    "state": state,
                    "classification": classification,
                }
            )

        candidates = sorted(candidates)
        diagnostics.sort(key=lambda item: (item["serial"], item["classification"]))
        if len(candidates) == 1:
            status = "ready"
            reason = "one_authorized_usb_quest_2"
            serial: Optional[str] = candidates[0]
        elif len(candidates) > 1:
            status = "ambiguous"
            reason = "multiple_authorized_usb_quest_2"
            serial = None
        else:
            status = "not_ready"
            serial = None
            classes = {item["classification"] for item in diagnostics}
            if not diagnostics:
                reason = "no_adb_devices"
            elif classes == {"wireless_transport"}:
                reason = "wireless_only"
            elif "not_authorized" in classes and classes <= {"not_authorized", "wireless_transport"}:
                reason = "quest_not_authorized_or_wireless"
            elif classes == {"usb_non_quest_2"}:
                reason = "usb_non_quest_2_only"
            else:
                reason = "no_authorized_usb_quest_2"
        return {
            "status": status,
            "ready": status == "ready",
            "reason": reason,
            "serial": serial,
            "candidate_serials": candidates,
            "device_diagnostics": diagnostics,
        }

    def resolve_experiment1_usb_target(self, adb: Optional[dict] = None) -> dict:
        """Resolve the sole server-authoritative Experiment-1 Real Quest target."""

        snapshot = adb if isinstance(adb, dict) else self.adb_status()
        existing = snapshot.get("experiment1_usb_target")
        if isinstance(existing, dict):
            return dict(existing)
        return self._resolve_experiment1_usb_target_from_devices(snapshot.get("devices"))

    def _adb_device(self, args: Sequence[str], success_message: str) -> dict:
        """
        Run an ADB command targeting a specific authorized device.

        Parameters
        ----------
        args : Sequence[str]
            The arguments for the adb command.
        success_message : str
            The message to return on a successful execution.

        Returns
        -------
        dict
            The command status, including stdout details or error messages.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            # Target the specific authorized device
            result = self._runner.run(["adb", "-s", serial, *args])
            return self._emulator_marker({
                "status": "ok",
                "message": success_message,
                "details": result.stdout,
                "serial": serial,
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB command failed. Is the headset connected and authorized?",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def adb_get_state(self, serial: Optional[str] = None) -> dict:
        """
        Positively confirm ADB transport reachability via `adb get-state`.

        Distinct from ``adb_status()``/``adb devices -l``: this directly asks
        the ADB daemon for one device's transport state. It exists as the
        first of the two VR link-loss failure shapes
        (``vr.link_loss_detector.VrLinkLossDetector``) -- a raised/errored
        `adb get-state` means the daemon itself cannot reach the device
        (unplugged, daemon issue, USB bus reset), which an empty
        `adb devices -l` listing alone does not distinguish from "never
        connected".

        Parameters
        ----------
        serial : Optional[str]
            Scope the query to one device serial. When omitted, targets
            whatever single device `adb get-state` resolves on its own
            (fails ambiguously with more than one attached, same as real
            `adb` behavior).

        Returns
        -------
        dict
            ``{"status": "ok", "state": <device|offline|unknown>, "serial": ...}``
            on success, or ``{"status": "error", "message": ...}`` -- this
            method never raises; every ADB/transport failure is caught and
            reported through the status field instead.
        """
        try:
            args = ["-s", serial, "get-state"] if serial else ["get-state"]
            result = self._runner.run(["adb", *args])
            state = result.stdout.strip()
            return self._emulator_marker({
                "status": "ok",
                "state": state,
                "serial": serial,
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "adb get-state failed (device unreachable).",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def adb_status(self) -> dict:
        """
        Check the status of the local ADB installation and connected devices.

        Returns
        -------
        dict
            A snapshot containing host OS details and connected device status.
        """
        host_os = platform.system() or "Unknown"
        try:
            result = self._runner.run(["adb", "devices", "-l"])
        except FileNotFoundError:
            return {
                "status": "missing",
                "host_os": host_os,
                "adb_available": False,
                "connected": False,
                "authorized": False,
                "message": "ADB is not installed or not in PATH.",
                "devices": [],
            }
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "host_os": host_os,
                "adb_available": True,
                "connected": False,
                "authorized": False,
                "message": "ADB status check failed.",
                "details": exc.stderr,
                "devices": [],
            }
        except Exception as exc:
            return {
                "status": "error",
                "host_os": host_os,
                "adb_available": False,
                "connected": False,
                "authorized": False,
                "message": str(exc),
                "devices": [],
            }

        devices = self._parse_adb_devices(result.stdout)
        authorized = [device for device in devices if device["state"] == "device"]
        unauthorized = [device for device in devices if device["state"] == "unauthorized"]

        if authorized:
            status = "authorized"
            message = f"ADB authorized for {len(authorized)} device(s)."
        elif unauthorized:
            status = "unauthorized"
            message = "Headset detected but not authorized. Enable developer mode/MTP notification, then accept USB debugging in the headset."
        elif devices:
            status = "not_ready"
            states = ", ".join(sorted({device["state"] for device in devices}))
            message = f"ADB found device(s), but none are ready: {states}."
        else:
            status = "no_device"
            message = "ADB is available, but no headset is detected."

        payload = {
            "status": status,
            "host_os": host_os,
            "adb_available": True,
            "connected": bool(devices),
            "authorized": bool(authorized),
            "device_count": len(devices),
            "authorized_count": len(authorized),
            "unauthorized_count": len(unauthorized),
            "message": message,
            "devices": devices,
            "details": result.stdout,
        }
        payload["experiment1_usb_target"] = self._resolve_experiment1_usb_target_from_devices(devices)
        if self.is_emulator_enabled:
            payload.update(
                {
                    "status": "emulated",
                    "host_os": "Synthetic",
                    "message": "Quest headset emulator active. No physical headset is being used.",
                }
            )
        return self._emulator_marker(payload)

    @staticmethod
    def _parse_adb_devices(output: str) -> list[dict]:
        """
        Parse the standard output of 'adb devices -l'.

        Parameters
        ----------
        output : str
            The raw stdout string from ADB.

        Returns
        -------
        list[dict]
            A list of parsed device dictionaries (serial, state, details).
        """
        devices: list[dict] = []
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("list of devices"):
                continue

            parts = line.split()
            if len(parts) < 2:
                continue

            devices.append(
                {
                    "serial": parts[0],
                    "state": parts[1],
                    "details": " ".join(parts[2:]),
                }
            )
        return devices

    def restart_adb_server(self) -> dict:
        """
        Restart the ADB server (kill and start).

        Returns
        -------
        dict
            The operation status and updated ADB status.
        """
        try:
            self._adb_raw(["kill-server"])
            start_result = self._adb_raw(["start-server"])
            status = self.adb_status()
            return self._emulator_marker({
                "status": "ok",
                "message": "ADB server restarted. If the headset is still unauthorized, unplug/replug USB while wearing the headset and recheck.",
                "details": start_result.stdout,
                "adb": status,
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB server restart failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def disconnect_wireless(self) -> dict:
        """Retain legacy sandbox-call compatibility without a wireless ADB action."""

        return self._emulator_marker({
            "status": "not_applicable",
            "message": (
                "Wireless ADB disconnect is not an Experiment-1 operation; "
                "the server accepts only the bound USB Quest 2 target."
            ),
        })

    def reverse_port(self, port: int, *, host_port: Optional[int] = None) -> dict:
        """
        Create a reverse TCP tunnel from the headset to the host PC over USB.

        Parameters
        ----------
        port: int
            The headset-side port (what the browser connects to).
        host_port: int, optional
            The host-side port to tunnel to. Defaults to ``port`` (the
            original same-port-both-sides behavior). callers pass a
            fixed headset-side ``port=DEVTOOLS_FIXED_ORIGIN_PORT`` (8000)
            with ``host_port`` set to wherever the app actually listens.

        Returns
        -------
        dict
            The status of the reverse port setup.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            resolved_host_port = int(host_port) if host_port is not None else int(port)
            headset_spec = f"tcp:{int(port)}"
            host_spec = f"tcp:{resolved_host_port}"
            result = self._runner.run(["adb", "-s", serial, "reverse", headset_spec, host_spec])
            return self._emulator_marker({
                "status": "ok",
                "message": f"USB reverse tunnel active: headset 127.0.0.1:{int(port)} -> PC 127.0.0.1:{resolved_host_port}.",
                "details": result.stdout,
                "serial": serial,
                "port": int(port),
                "host_port": resolved_host_port,
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB reverse port setup failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def _devtools_forward(self, serial: str, devtools_port: int) -> dict:
        """``adb forward tcp:<devtools_port> localabstract:chrome_devtools_remote``
        the ONLY way to reach the Oculus Browser's DevTools socket."""
        try:
            result = self._runner.run([
                "adb", "-s", serial, "forward", f"tcp:{int(devtools_port)}", "localabstract:chrome_devtools_remote",
            ])
            return {"status": "ok", "details": result.stdout, "port": int(devtools_port)}
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {"status": "error", "message": "DevTools forward setup failed.", "details": exc.stderr}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def _devtools_forward_remove(self, serial: str, devtools_port: int) -> dict:
        try:
            result = self._runner.run(["adb", "-s", serial, "forward", "--remove", f"tcp:{int(devtools_port)}"])
            return {"status": "ok", "details": result.stdout}
        except Exception as exc:  # best-effort teardown -- never raises
            return {"status": "error", "message": str(exc)}

    def _devtools_client(self, serial: str, devtools_port: int) -> BrowserDevTools:
        return self._devtools_client_factory(self, serial, devtools_port)

    def set_page_refresh_rate(
        self, hz: int, *, needle: Optional[str] = None, devtools_port: Optional[int] = None
    ) -> tuple[float, float]:
        """Set the currently-loaded page's target WebXR refresh rate over
        the DevTools channel -- the lane-B calibration transition
        driver interface: ``Callable[[int], tuple[float, float]]``.

        ``needle`` identifies the tab (e.g. the run's own ``_imm_nonce`` or
        session id). unlike
        ``enter_immersive_verified``, this method is called stand-alone by
        lane B's calibration driver, so it sets up its OWN DevTools socket
        forward (``adb forward tcp:<devtools_port>
        localabstract:chrome_devtools_remote``) and removes it again in
        ``finally`` -- it does not assume one is already up from a prior
        call. Raises :class:`vr.browser_devtools.DevToolsError` (plain
        English; a forward-setup failure is wrapped the same way, or
        ``ValueError`` for an out-of-set rate) rather than returning an
        error dict -- lane B's driver signature expects a `(t_command,
        t_ack)` pair or an exception, never a status string.

        (calibration/refresh-rate driver parity) the
        calibration route's own transition driver
        (``eeg.routes_diagnostics_calibration_qc._quest_transition_driver``)
        calls this with only ``rate_hz`` -- it has no nonce of its own to
        pass. ``needle`` is now optional: when omitted, the needle recorded
        by the most recent successful ``enter_immersive_verified`` call is
        used instead (``self._immersive_needle``). An explicit ``needle``
        always wins over the recorded one. If neither is available this
        fails closed with :class:`vr.browser_devtools.DevToolsError` (a
        ``RuntimeError`` subclass, so callers that only catch
        ``RuntimeError`` still see it) rather than silently guessing at a
        tab or letting a ``TypeError`` from a missing argument surface
        instead. This holds on the emulator too  the
        emulator's synthetic settle is only returned inside a verified
        (emulated) immersive session, exactly as on the real headset.
        """
        resolved_needle = needle if needle is not None else self._immersive_needle
        # Hardware session 7: checked BEFORE the emulator branch.
        # The emulator used to skip it, so rehearsal could never show the
        # real-device refusal a Pre-run press met on the Quest. A
        # refresh-rate change needs a verified immersive session on either
        # path (the emulator's comes from the same enter_immersive_verified).
        if not resolved_needle:
            raise DevToolsError(
                "no verified immersive session: run the headset launch first"
            )
        if self.is_emulator_enabled:
            # emulator path: synthetic, deterministic (t_command, t_ack)
            # no DevTools session, ADB device or forward is involved.
            # same two steps as the real path -- drive the display
            # property first, then the page. ``from_hz`` keeps the synthetic
            # settle sized by the real rate change (the setprop below moves
            # the synthetic rate, as the legacy handler always did).
            from_hz = self.emulator.refresh_rate_hz
            # t_command is the moment of the setprop ("over ADB"), on the
            # emulator's own clock (``time.monotonic``, same as its t_ack).
            t_command = time.monotonic()
            self._set_refresh_property(self.emulator.serial, hz)
            self.emulator.settle_from_hz = from_hz
            _, t_ack = self.emulator.set_page_refresh_rate(hz)
            return (t_command, t_ack)
        device = self._authorized_device()
        if device is None:
            raise DevToolsError("No authorized USB ADB headset found for set_page_refresh_rate.")
        serial = device["serial"]
        port = int(devtools_port or DEFAULT_DEVTOOLS_HOST_PORT)
        forward_result = self._devtools_forward(serial, port)
        if forward_result.get("status") != "ok":
            raise DevToolsError(
                f"Could not forward the Oculus Browser DevTools socket over USB for "
                f"set_page_refresh_rate: {forward_result.get('message', 'unknown error')}"
            )
        try:
            # the display follows ``debug.oculus.refreshRate`` when it
            # is non-zero and that overrides WebXR updateTargetFrameRate, so
            # drive the property to the requested rate (read back) first.
            # ``t_command`` is the moment of the setprop, NOT the later WebXR
            # request: the property is what moves the display, so the settle
            # is measured from it (same start point as a Run's setprop
            # "over ADB"). Clock-agnostic: the host time spent on the setprop
            # and its read-back (``lead``, a monotonic interval) is subtracted
            # from the client's own t_command, so t_command lands at the
            # setprop on whatever clock the client reports t_ack. The
            # read-back ``getprop`` falls after the setprop, so it is part of
            # the measured settle; that errs conservative (longer settle,
            # larger window).
            setprop_started = time.monotonic()
            self._set_refresh_property(serial, hz)
            client = self._devtools_client(serial, port)
            lead = time.monotonic() - setprop_started
            try:
                client_t_command, t_ack = client.set_target_rate(
                    resolved_needle, hz, allowed_rates=REFRESH_RATES_HZ
                )
                return (client_t_command - lead, t_ack)
            except DevToolsError as exc:
                if "did not acknowledge target rate" not in str(exc):
                    raise
                try:
                    prop = self._read_refresh_property(serial)
                except Exception:  # noqa: BLE001 -- diagnostic only
                    prop = None
                if prop not in (None, 0) and prop != int(hz):
                    raise DevToolsError(
                        f"{exc}; debug.oculus.refreshRate={prop} is overriding the request"
                    ) from exc
                raise
        finally:
            self._devtools_forward_remove(serial, port)

    def _read_refresh_property(self, serial: str) -> Optional[int]:
        """``getprop debug.oculus.refreshRate`` as an int (``None`` if unset)."""
        out = self._runner.run(["adb", "-s", serial, "shell", "getprop", "debug.oculus.refreshRate"]).stdout
        text = (out or "").strip()
        return int(text) if text else None

    def _set_refresh_property(self, serial: str, hz: int) -> None:
        """``setprop debug.oculus.refreshRate <hz>`` and read it back.

        The property drives the display and overrides the page's WebXR
        ``updateTargetFrameRate``; a value left by a Run's per-block setprop
        would make the response check's page request a no-op. A read-back
        that disagrees raises :class:`DevToolsError`."""
        rate = int(hz)
        self._runner.run(["adb", "-s", serial, "shell", "setprop", "debug.oculus.refreshRate", str(rate)])
        got = self._read_refresh_property(serial)
        if got != rate:
            raise DevToolsError(
                f"debug.oculus.refreshRate read back {got!r} after setting {rate}; "
                f"the display rate cannot be driven by the page request"
            )

    def power_status(self) -> dict:
        """
        Check the power status of the headset (wakefulness, screen timeout).

        Returns
        -------
        dict
            The power status details.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized ADB headset found.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            power = self._runner.run(["adb", "-s", serial, "shell", "dumpsys", "power"]).stdout
            timeout = self._runner.run(["adb", "-s", serial, "shell", "settings", "get", "system", "screen_off_timeout"]).stdout.strip()
            stay_on = self._runner.run(["adb", "-s", serial, "shell", "settings", "get", "global", "stay_on_while_plugged_in"]).stdout.strip()
            return self._emulator_marker({
                "status": "ok",
                "serial": serial,
                "screen_off_timeout_ms": timeout,
                "stay_on_while_plugged_in": stay_on,
                "wakefulness": self._extract_power_value(power, "mWakefulness"),
                "stay_on": self._extract_power_value(power, "mStayOn"),
                "holding_display_suspend_blocker": self._extract_power_value(power, "mHoldingDisplaySuspendBlocker"),
                "holding_wake_lock_suspend_blocker": self._extract_power_value(power, "mHoldingWakeLockSuspendBlocker"),
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB power status check failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    @staticmethod
    def _extract_power_value(output: str, key: str) -> Optional[str]:
        """
        Extract a value from dumpsys power output.

        Parameters
        ----------
        output : str
            The output string from 'dumpsys power'.
        key : str
            The key to look for (e.g., 'mWakefulness').

        Returns
        -------
        Optional[str]
            The extracted value, or None.
        """
        prefix = f"{key}="
        for line in output.splitlines():
            clean = line.strip()
            if clean.startswith(prefix):
                return clean[len(prefix) :]
        return None

    # VR page self-report --------------------------
    #
    # The page itself (static/vr.html) POSTs here so the server can tell
    # "a tap was sent" apart from "a WebXR session actually started" -- ADB
    # dumpsys can see the former, never the latter.

    def record_page_report(self, report: dict) -> dict:
        """
        Record a self-report POSTed by the VR page (session state, browser-
        reported refresh rate, immersive-button screen position).

        Parameters
        ----------
        report : dict
            ``{"xr_session_state": "started"|"ended"|None,
            "refresh_rate_hz": float|None, "button_rect": dict|None}``.

        Returns
        -------
        dict
            Acknowledgement.
        """
        self._page_report = PageImmersiveReport(
            xr_session_state=report.get("xr_session_state"),
            refresh_rate_hz=report.get("refresh_rate_hz"),
            button_rect=report.get("button_rect"),
            attempt_nonce=report.get("attempt_nonce"),
            received_monotonic=time.monotonic(),
        )
        # Pre-run clean-up: the page re-posts its
        # button position every 500 ms (static/vr.html), and each such report
        # REPLACES ``_page_report`` with one that has no ``xr_session_state``.
        # The page-level exit check therefore missed a real ``ended`` report
        # whenever a position report landed before its 250 ms poll read it,
        # and the Pre-run note "Leaving the immersive view could not be
        # confirmed" appeared although the exit had worked. The session-state
        # event is kept here on its own, so a later position report cannot
        # overwrite it. ``get_page_report`` itself is unchanged.
        if report.get("xr_session_state") is not None:
            self._xr_session_event = {
                "xr_session_state": report.get("xr_session_state"),
                "received_monotonic": self._page_report.received_monotonic,
            }
        return {"status": "ok"}

    def get_xr_session_event(self) -> Optional[dict]:
        """The most recent page report that carried an ``xr_session_state``
        (``"started"``/``"ended"``), or ``None`` since the last
        :meth:`clear_page_report`. Unlike :meth:`get_page_report` it is not
        replaced by a later button-position report."""
        event = getattr(self, "_xr_session_event", None)
        return dict(event) if event else None

    def get_page_report(self) -> Optional[dict]:
        """Return the last page self-report, or ``None`` if none has arrived."""
        if self._page_report is None:
            return None
        return self._page_report.to_dict()

    def clear_page_report(self) -> None:
        """Discard any prior page self-report so a stale one cannot be mistaken
        for confirmation of the attempt about to start."""
        self._page_report = None
        self._xr_session_event = None

    def _run_device_sequence(self, commands: Sequence[tuple[Sequence[str], str]], success_message: str) -> dict:
        """
        Run a sequence of ADB commands against the authorized device.

        Parameters
        ----------
        commands : Sequence[tuple[Sequence[str], str]]
            A list of command tuples: (arguments, label).
        success_message : str
            The message to return on success.

        Returns
        -------
        dict
            The cumulative status of the executed commands.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            steps = []
            for args, label in commands:
                result = self._runner.run(["adb", "-s", serial, *args])
                steps.append({"step": label, "stdout": result.stdout, "stderr": result.stderr})

            return self._emulator_marker({
                "status": "ok",
                "message": success_message,
                "serial": serial,
                "steps": steps,
                "power": self.power_status(),
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB command failed. Is the headset connected and authorized?",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def _configured_shell_args(self, command: str) -> list[str]:
        clean = self.adb_command_config.validate_shell_command(command)
        parts = shlex.split(clean)
        if not parts:
            raise ValueError("Configured ADB shell command is empty")
        if parts[0].lower() == "shell":
            return parts
        return ["shell", *parts]

    def _run_configured_shell_command(self, *, command: str, label: str, success_message: str) -> dict:
        try:
            args = self._configured_shell_args(command)
            return self._run_device_sequence([(args, label)], success_message)
        except ValueError as exc:
            return {"status": "error", "message": str(exc), "step": label}

    def disable_screen_timeout_for_experiment(self) -> dict:
        """
        Set the Quest screen timeout to the experiment hold-open value.

        Returns
        -------
        dict
            The execution status.
        """
        return self._run_configured_shell_command(
            command=self.adb_command_config.disable_timeout_command,
            label="disable_screen_timeout",
            success_message="Quest experiment screen timeout applied.",
        )

    def restore_screen_timeout_default(self) -> dict:
        """
        Restore the Quest screen timeout default used after protocol cleanup.

        Returns
        -------
        dict
            The execution status.
        """
        return self._run_configured_shell_command(
            command=self.adb_command_config.restore_timeout_command,
            label="restore_screen_timeout",
            success_message="Quest screen timeout default restored.",
        )

    def force_wake(self) -> dict:
        """
        Force the headset into an awake display state using the configured command.

        Returns
        -------
        dict
            The execution status.
        """
        return self._run_configured_shell_command(
            command=self.adb_command_config.wake_command,
            label="wake",
            success_message="Configured Quest wake command sent.",
        )

    def force_sleep(self) -> dict:
        """
        Force the headset into a sleep display state using the configured command.

        Returns
        -------
        dict
            The execution status.
        """
        return self._run_configured_shell_command(
            command=self.adb_command_config.sleep_command,
            label="sleep",
            success_message="Configured Quest sleep command sent.",
        )

    def force_refresh_rate(self, hz: int) -> dict:
        """
        Force the headset to run at a specific refresh rate.

        Parameters
        ----------
        hz : int
            The requested refresh rate (must be in SANDBOX_REFRESH_RATES).

        Returns
        -------
        dict
            The operation status.
        """
        normalized_hz = int(hz)
        if normalized_hz not in SANDBOX_REFRESH_RATES:
            return {"status": "error", "message": f"Unsupported Quest refresh rate '{hz}'."}

        result = self._adb_device(
            ["shell", "setprop", "debug.oculus.refreshRate", str(normalized_hz)],
            f"Refresh rate forced to {normalized_hz}Hz.",
        )
        if result.get("status") == "ok":
            result["refresh_rate"] = self.refresh_rate_status()
        return result

    def refresh_rate_status(self) -> dict:
        """
        Retrieve the current refresh rate set on the headset.

        Returns
        -------
        dict
            The refresh rate configuration and actual display value.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            prop = self._runner.run(["adb", "-s", serial, "shell", "getprop", "debug.oculus.refreshRate"]).stdout.strip()
            display = self._runner.run(["adb", "-s", serial, "shell", "dumpsys", "display"]).stdout
            parsed = self._parse_display_refresh_rate(display)
            return self._emulator_marker({
                "status": "ok",
                "serial": serial,
                "debug_oculus_refresh_rate": prop or "",
                "adb_configured_rate_hz": float(prop) if prop and prop.replace(".", "", 1).isdigit() else None,
                "display_refresh_rate_hz": parsed["value_hz"],
                "adb_active_mode_hz": parsed["value_hz"] if parsed["confidence"] == "unambiguous" else None,
                "active_mode_parse": parsed,
                "evidence_provenance": {
                    "source": "adb_dumpsys_display",
                    "synthetic": bool(self.is_emulator_enabled),
                    "parser_version": "quest_display_active_mode.v1",
                    "raw_output_sha256": hashlib.sha256(display.encode("utf-8", errors="replace")).hexdigest(),
                },
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB refresh-rate status failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def refresh_evidence_snapshot(self, refresh: Optional[dict] = None) -> dict:
        """Collect one serialized excluded-interval Quest evidence snapshot.

        ``refresh`` is an already-taken ``refresh_rate_status`` read
        -- the ADB re-read's verdict read -- used as the snapshot's refresh
        evidence instead of reading it again, so the verdict rests on the
        read that matched (or the last in-limit read when none did).
        """

        started = time.perf_counter()
        refresh = dict(refresh) if refresh is not None else self.refresh_rate_status()
        power = self.power_status()
        brightness = self.brightness_status()
        focus = self.vr_focus_status()
        wakefulness = power.get("wakefulness")
        holding_display = str(power.get("holding_display_suspend_blocker") or "").lower()
        display_active = holding_display == "true" and str(wakefulness or "").lower() == "awake"
        return self._emulator_marker({
            "status": "ok" if all(item.get("status") == "ok" for item in (refresh, power, brightness, focus)) else "incomplete",
            "refresh_rate": refresh,
            "power": power,
            "brightness": brightness,
            "focus": focus,
            "adb_active_mode_hz": refresh.get("adb_active_mode_hz"),
            "display_active": display_active,
            "headset_wake_state": wakefulness,
            "brightness_percent": brightness.get("percent"),
            "browser_visible_vr": focus.get("browser_is_visible_vr"),
            # The deterministic synthetic headset state is backend-owned and
            # continuously observable. Real ADB brightness is only sampled at
            # excluded boundaries and cannot establish continuous adherence.
            "continuous_brightness_observable": bool(self.is_emulator_enabled),
            "capture_duration_seconds": time.perf_counter() - started,
            "evidence_provenance": {
                "source": "quest_service_serialized_composite_snapshot.v1",
                "synthetic": bool(self.is_emulator_enabled),
                "hardware_interface_status": "synthetic_only" if self.is_emulator_enabled else "provisional",
            },
        })

    @staticmethod
    def _extract_display_refresh_rate(output: str) -> Optional[float]:
        """
        Extract the current refresh rate from dumpsys display output.

        Parameters
        ----------
        output : str
            The output string from 'dumpsys display'.

        Returns
        -------
        Optional[float]
            The extracted refresh rate, or None.

        Notes
        -----
        The provisional active-mode candidate is the built-in screen's
        ``renderFrameRate``. This is not a hardware-confirmed scientific
        interface. The previous parser returned the first
        ``DisplayMode{... refreshRate=...}``
        line instead -- always the maximum *supported* mode (120 Hz) -- so a real
        change to e.g. 72 Hz still read as 120 and made the operator distrust the
        whole refresh-rate pipeline.
        """
        return QuestService._parse_display_refresh_rate(output)["value_hz"]

    @staticmethod
    def _parse_display_refresh_rate(output: str) -> dict:
        """Return candidates and confidence without hiding parser ambiguity."""

        built_in: list[float] = []
        render: list[float] = []
        for line in output.splitlines():
            match = re.search(r"renderFrameRate[=\s]+([0-9]+(?:\.[0-9]+)?)", line)
            if not match:
                continue
            try:
                value = float(round(float(match.group(1))))
            except ValueError:
                continue
            if not (1 <= value <= 240):
                continue
            if "Built-in Screen" in line:
                built_in.append(value)
            render.append(value)
        chosen = built_in or render
        unique = sorted(set(chosen))
        if len(unique) == 1:
            return {
                "value_hz": unique[0],
                "candidates_hz": sorted(set(render)),
                "confidence": "unambiguous",
                "rule": "built_in_renderFrameRate" if built_in else "renderFrameRate",
                "parser_version": "quest_display_active_mode.v1",
            }
        if len(unique) > 1:
            return {
                "value_hz": None,
                "candidates_hz": unique,
                "confidence": "ambiguous",
                "rule": "built_in_renderFrameRate" if built_in else "renderFrameRate",
                "parser_version": "quest_display_active_mode.v1",
            }
        # Legacy fallback for firmware without renderFrameRate: only trust the
        # ACTIVE-mode marker, never the supported-mode list.
        for line in output.splitlines():
            clean = line.strip()
            if "mActiveMode" not in clean and "mRefreshRate" not in clean:
                continue
            for raw_token in clean.replace("=", " ").replace(",", " ").split():
                token = raw_token.strip().strip("{}[](),").rstrip("Hz").strip("{}[](),")
                try:
                    value = float(token)
                except ValueError:
                    continue
                if 1 <= value <= 240:
                    rounded = float(round(value))
                    return {
                        "value_hz": rounded,
                        "candidates_hz": [rounded],
                        "confidence": "unambiguous",
                        "rule": "legacy_active_mode",
                        "parser_version": "quest_display_active_mode.v1",
                    }
        return {
            "value_hz": None,
            "candidates_hz": [],
            "confidence": "unavailable",
            "rule": None,
            "parser_version": "quest_display_active_mode.v1",
        }

    def vr_focus_status(self) -> dict:
        """
        Check which VR app is currently focused and rendering.

        Returns
        -------
        dict
            The focus status and details about active rendering clients.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            output = self._runner.run(["adb", "-s", serial, "shell", "dumpsys", "vrfocus"]).stdout
            window_focus = self._extract_label_value(output, "Window Focus")
            top_activity = self._extract_label_value(output, "Top Activity")
            immersive_app = self._extract_label_value(output, "Immersive App")
            rendering_clients = self._extract_label_value(output, "Clients currently rendering")
            browser_is_immersive = "com.oculus.browser" in (immersive_app or "")
            browser_is_rendering = "com.oculus.browser" in (rendering_clients or "")
            link_streaming_active = any(
                LINK_STREAMING_PACKAGE in (value or "")
                for value in (immersive_app, top_activity, window_focus, rendering_clients)
            )
            return self._emulator_marker({
                "status": "ok",
                "serial": serial,
                "window_focus": window_focus,
                "top_activity": top_activity,
                "immersive_app": immersive_app,
                "rendering_clients": rendering_clients,
                "browser_is_immersive": browser_is_immersive,
                "browser_is_rendering": browser_is_rendering,
                "browser_is_visible_vr": browser_is_immersive and browser_is_rendering,
                "link_streaming_active": link_streaming_active,
                "link_streaming_hint": (
                    "Quest Link (PC VR streaming) is holding the immersive view. Close Meta Quest Link "
                    "on the PC or force-stop the streaming client so the standalone Browser can open."
                    if link_streaming_active else None
                ),
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB VR focus status failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    @staticmethod
    def _extract_label_value(output: str, label: str) -> Optional[str]:
        """
        Extract a value from a labeled line in dumpsys output.

        Parameters
        ----------
        output : str
            The output string from dumpsys.
        label : str
            The label to search for (case-insensitive).

        Returns
        -------
        Optional[str]
            The extracted value, or None if not found.
        """
        lines = output.splitlines()
        for index, line in enumerate(lines):
            clean = line.strip()
            inline_match = clean.lower().startswith(label.lower())
            block_match = clean.strip(" =").lower() == label.lower()
            if not inline_match and not block_match:
                continue
            if inline_match and "=" in clean:
                value = clean.split("=", 1)[1].strip()
                if value:
                    return value
            if inline_match and ":" in clean:
                value = clean.split(":", 1)[1].strip()
                if value:
                    return value
            for next_line in lines[index + 1 :]:
                candidate = next_line.strip()
                if not candidate:
                    continue
                if candidate.startswith("="):
                    break
                return candidate
        return None

    def brightness_status(self) -> dict:
        """
        Retrieve the current display brightness level of the headset.

        Returns
        -------
        dict
            The brightness level and configuration mode.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            screen = self._runner.run(["adb", "-s", serial, "shell", "settings", "get", "system", "screen_brightness"]).stdout.strip()
            vr = self._runner.run(["adb", "-s", serial, "shell", "settings", "get", "system", "screen_brightness_for_vr"]).stdout.strip()
            mode = self._runner.run(["adb", "-s", serial, "shell", "settings", "get", "system", "screen_brightness_mode"]).stdout.strip()
            value = self._first_int(vr, screen, default=0)
            return self._emulator_marker({
                "status": "ok",
                "serial": serial,
                "screen_brightness": screen,
                "screen_brightness_for_vr": vr,
                "screen_brightness_mode": mode,
                "percent": round(value * 100 / 255),
            })
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB brightness status failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def set_brightness(self, percent: int) -> dict:
        """
        Set the headset display brightness.

        Parameters
        ----------
        percent : int
            The desired brightness level (1-100).

        Returns
        -------
        dict
            The operation status.
        """
        normalized_percent = max(1, min(100, int(percent)))
        value = max(1, min(255, round(normalized_percent * 255 / 100)))
        commands = [
            (["shell", "settings", "put", "system", "screen_brightness_mode", "0"], "manual_mode"),
            (["shell", "settings", "put", "system", "screen_brightness", str(value)], "screen_brightness"),
            (["shell", "settings", "put", "system", "screen_brightness_for_vr", str(value)], "screen_brightness_for_vr"),
        ]
        result = self._run_device_sequence(commands, f"Quest brightness set to {normalized_percent}%.")
        if result.get("status") == "ok":
            result["brightness"] = self.brightness_status()
        return result

    @staticmethod
    def _first_int(*values: str, default: int = 0) -> int:
        """
        Parse the first valid positive integer from a list of string candidates.

        Parameters
        ----------
        values : str
            A variable number of string values to test.
        default : int, optional
            The value to return if no valid integer is found, by default 0.

        Returns
        -------
        int
            The parsed integer or the default.
        """
        for value in values:
            try:
                parsed = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if parsed >= 0:
                return parsed
        return default

    def wake(self) -> dict:
        """
        Send a wake key event to the headset.

        Returns
        -------
        dict
            The execution status.
        """
        return self.force_wake()

    def sleep(self) -> dict:
        """
        Send a sleep key event to the headset.

        Returns
        -------
        dict
            The execution status.
        """
        return self.force_sleep()

    def continue_without_tracking(self, *, fallback_tap: bool = False) -> dict:
        """
        Attempt to dismiss the 'Continue without tracking' guardian dialog.

        Parameters
        ----------
        fallback_tap : bool, optional
            Whether to blind-tap the expected button coordinate if UIAutomator fails, by default False.

        Returns
        -------
        dict
            The operation status.
        """
        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            self._runner.run(["adb", "-s", serial, "shell", "uiautomator", "dump", "/sdcard/window.xml"])
            xml_result = self._runner.run(["adb", "-s", serial, "exec-out", "cat", "/sdcard/window.xml"])
            button = self._find_ui_node_by_text(xml_result.stdout, "Continue without tracking")
            if button is None:
                if fallback_tap:
                    x, y = (250, 467)
                    tap_result = self._runner.run(["adb", "-s", serial, "shell", "input", "tap", str(x), str(y)])
                    return self._emulator_marker({
                        "status": "fallback_tapped",
                        "message": "Guardian button was not visible to UIAutomator; fallback continue coordinate tapped.",
                        "serial": serial,
                        "x": x,
                        "y": y,
                        "details": tap_result.stdout,
                    })
                return self._emulator_marker({
                    "status": "not_present",
                    "message": "Guardian continue-without-tracking dialog is not present.",
                    "serial": serial,
                })

            x, y = self._bounds_center(button.get("bounds", ""))
            tap_result = self._runner.run(["adb", "-s", serial, "shell", "input", "tap", str(x), str(y)])
            return self._emulator_marker({
                "status": "ok",
                "message": "Guardian continue-without-tracking button tapped.",
                "serial": serial,
                "x": x,
                "y": y,
                "details": tap_result.stdout,
            })
        except ElementTree.ParseError as exc:
            return {"status": "error", "message": f"Could not parse UIAutomator XML: {exc}"}
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB Guardian dialog check failed.",
                "details": exc.stderr,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    @staticmethod
    def _find_ui_node_by_text(xml_text: str, text: str) -> Optional[dict]:
        """
        Find an XML node containing a specific text label.

        Parameters
        ----------
        xml_text : str
            The raw XML string from UIAutomator.
        text : str
            The exact text to search for.

        Returns
        -------
        Optional[dict]
            The attributes of the matching node, or None.
        """
        root = ElementTree.fromstring(xml_text)
        for node in root.iter("node"):
            if node.attrib.get("text") == text:
                return dict(node.attrib)
        return None

    @staticmethod
    def _bounds_center(bounds: str) -> tuple[int, int]:
        """
        Calculate the center coordinate of a UI element's bounding box.

        Parameters
        ----------
        bounds : str
            A bounds string in the format '[x1,y1][x2,y2]'.

        Returns
        -------
        tuple[int, int]
            The (x, y) center coordinates.
        """
        cleaned = bounds.replace("[", " ").replace("]", " ").replace(",", " ")
        values: list[int] = []
        for token in cleaned.split():
            try:
                values.append(int(token))
            except ValueError:
                continue
        if len(values) >= 4:
            return ((values[0] + values[2]) // 2, (values[1] + values[3]) // 2)
        return (250, 468)

    def stop_browser(self) -> dict:
        """
        Force-stop the Oculus Browser app on the headset.

        Returns
        -------
        dict
            The operation status.
        """
        return self._adb_device(
            ["shell", "am", "force-stop", "com.oculus.browser"],
            "Oculus Browser force-stopped.",
        )

    def stop_link_streaming(self) -> dict:
        """
        Force-stop the Quest Link / Air Link streaming client so the standalone
        Oculus Browser can take the immersive foreground.

        When the headset is USB-connected to a PC running Meta Quest Link, it
        drops into ``com.oculus.xrstreamingclient`` (PC VR streaming), which owns
        the immersive display. In that mode the standalone Browser launch intent
        never surfaces in VR. Force-stopping the streaming client drops the
        headset back to Home so the Browser can become the active VR app. This is
        independent of the ADB reverse tunnel, so USB connectivity is unaffected.

        Returns
        -------
        dict
            The operation status.
        """
        return self._adb_device(
            ["shell", "am", "force-stop", LINK_STREAMING_PACKAGE],
            "Quest Link streaming client force-stopped (returned headset to Home).",
        )

    def disable_link_streaming(self, *, attempts: int = 1, retry_delay_s: float = 0.25) -> dict:
        """
        Disable the Quest Link streaming client so it cannot be launched.

        ``force-stop`` alone loses to the headset watchdog, which respawns the
        client while a Link host is present. ``pm disable-user`` makes the
        package unlaunchable until re-enabled, keeping the headset standalone even
        with the Meta Quest Link app still installed and running on the PC. No
        root needed, and it does not touch the ADB reverse tunnel. Reversible via
        :meth:`enable_link_streaming`.

        Returns
        -------
        dict
            Per-package disable status.
        """
        device = self._authorized_device()
        if device is None:
            return {
                "status": "error",
                "message": "No authorized ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                "adb": self.adb_status(),
            }
        serial = device["serial"]

        def shell(args):
            try:
                result = self._runner.run(["adb", "-s", serial, "shell", *args])
                return f"{result.stdout or ''}{result.stderr or ''}".strip()
            except Exception as exc:  # pragma: no cover - defensive
                return f"error: {exc}"

        max_attempts = max(1, int(attempts or 1))
        packages = []
        for package in LINK_STREAMING_PACKAGES:
            package_attempts = []
            disabled = False
            method = "disable-user"
            output = ""
            for attempt in range(1, max_attempts + 1):
                shell(["am", "force-stop", package])
                # Try disable-user first; fall back to suspend if the shell user is not
                # allowed to disable this system package (some Quest builds refuse it).
                disable_output = shell(["pm", "disable-user", "--user", "0", package])
                method = "disable-user"
                output = disable_output
                disabled = "disabled-user" in disable_output.lower() or "new state: disabled" in disable_output.lower()
                if not disabled:
                    # Fall back to package suspend when the shell user cannot disable a
                    # system package. "suspended" in the output confirms it took.
                    suspend_output = shell(["pm", "suspend", "--user", "0", package])
                    method = "suspend"
                    output = f"disable-user: {disable_output or '(no output)'} | suspend: {suspend_output or '(no output)'}"
                    disabled = "suspended" in suspend_output.lower()

                disabled_packages = shell(["pm", "list", "packages", "-d"])
                if package in disabled_packages:
                    disabled = True
                    method = f"{method}+verify"

                package_attempts.append({
                    "attempt": attempt,
                    "disabled": disabled,
                    "method": method,
                    "output": output,
                    "disabled_packages": disabled_packages,
                })
                if disabled:
                    break
                if attempt < max_attempts:
                    time.sleep(max(0.0, float(retry_delay_s)))
            packages.append({
                "package": package,
                "disabled": disabled,
                "method": method,
                "output": output,
                "attempts": package_attempts,
            })
        any_disabled = any(item["disabled"] for item in packages)
        return self._emulator_marker({
            "status": "ok" if any_disabled else "error",
            "message": (
                "Quest Link streaming disabled; the headset will stay standalone. Re-enable it to use Link again."
                if any_disabled
                else f"Could not disable the Link streaming client after {max_attempts} attempt(s) "
                     "(pm disable-user/suspend were refused). "
                     "Run Link Diagnostics to see the headset's state, then press Disable Quest Link again. "
                     "If Link still cannot be disabled, stop here and note the time; everything recorded so far is kept."
            ),
            "serial": serial,
            "attempt_count": max_attempts,
            "packages": packages,
        })

    def enable_link_streaming(self) -> dict:
        """
        Re-enable the Quest Link streaming client previously disabled by
        :meth:`disable_link_streaming`, restoring normal Quest Link behaviour.

        Returns
        -------
        dict
            Per-package enable status.
        """
        device = self._authorized_device()
        if device is None:
            return {
                "status": "error",
                "message": "No authorized ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                "adb": self.adb_status(),
            }
        serial = device["serial"]

        def shell(args):
            try:
                result = self._runner.run(["adb", "-s", serial, "shell", *args])
                return f"{result.stdout or ''}{result.stderr or ''}".strip()
            except Exception as exc:  # pragma: no cover - defensive
                return f"error: {exc}"

        packages = []
        for package in LINK_STREAMING_PACKAGES:
            # Reverse both possible disable methods (disable-user and suspend).
            enable_output = shell(["pm", "enable", package])
            unsuspend_output = shell(["pm", "unsuspend", "--user", "0", package])
            output = f"enable: {enable_output or '(no output)'} | unsuspend: {unsuspend_output or '(no output)'}"
            enabled = "new state: enabled" in enable_output.lower() or "unsuspended" in unsuspend_output.lower()
            packages.append({"package": package, "enabled": enabled, "output": output})
        any_enabled = any(item["enabled"] for item in packages)
        return self._emulator_marker({
            "status": "ok" if any_enabled else "error",
            "message": (
                "Quest Link streaming re-enabled."
                if any_enabled
                else "Could not re-enable the Link streaming client. Check ADB and the package name."
            ),
            "serial": serial,
            "packages": packages,
        })

    def link_diagnostics(self) -> dict:
        """
        Gather what the headset is doing around Link/streaming, to identify every
        package that respawns and hold the immersive foreground.

        Returns
        -------
        dict
            The current VR focus, running Oculus processes, candidate
            streaming/Link packages, and which of them are disabled.
        """
        device = self._authorized_device()
        if device is None:
            return {
                "status": "error",
                "message": "No authorized ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                "adb": self.adb_status(),
            }
        serial = device["serial"]

        def shell(args: Sequence[str]) -> str:
            try:
                return self._runner.run(["adb", "-s", serial, "shell", *args]).stdout or ""
            except Exception:
                return ""

        vrfocus = shell(["dumpsys", "vrfocus"])
        package_list = shell(["pm", "list", "packages"])
        keywords = ("stream", "xrstreaming", "link", "vrshell", "systemux", "dash")
        candidate_packages = sorted({
            line.split(":", 1)[-1].strip()
            for line in package_list.splitlines()
            if any(keyword in line.lower() for keyword in keywords) and ":" in line
        })
        running = shell(["ps", "-A"])
        running_oculus = [line.strip() for line in running.splitlines() if "oculus" in line.lower()]
        disabled_list = shell(["pm", "list", "packages", "-d"])
        disabled_packages = sorted({
            line.split(":", 1)[-1].strip() for line in disabled_list.splitlines() if ":" in line
        })
        return self._emulator_marker({
            "status": "ok",
            "serial": serial,
            "immersive_app": self._extract_label_value(vrfocus, "Immersive App"),
            "top_activity": self._extract_label_value(vrfocus, "Top Activity"),
            "candidate_packages": candidate_packages,
            "running_oculus_processes": running_oculus,
            "disabled_packages": disabled_packages,
            "link_packages_disabled": [pkg for pkg in LINK_STREAMING_PACKAGES if pkg in disabled_packages],
        })

    def launch_url(self, url: str) -> dict:
        """
        Launch a specific URL in the Oculus Browser.

        Parameters
        ----------
        url : str
            The URL to open.

        Returns
        -------
        dict
            The operation status.
        """
        return self._adb_device(
            [
                "shell",
                "am",
                "start",
                "-n",
                "com.oculus.browser/com.oculus.browser.OculusLauncherActivity",
                "-a",
                "android.intent.action.VIEW",
                "-c",
                "android.intent.category.BROWSABLE",
                "-d",
                shlex.quote(url),
            ],
            f"Launch intent sent for {url}.",
        )

    def _save_diagnostic_screenshot(self, stage: str) -> Optional[str]:
        """Save a screencap for a failed verified immersive-entry attempt
        under the server's data root, returning the saved path (or None if
        the capture itself failed -- a diagnostic screenshot is best-effort
        and must never mask the real failure it is documenting)."""
        try:
            shot = self.screenshot_png()
            if shot.get("status") != "ok" or not shot.get("content"):
                return None
            VR_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
            filename = f"enter_immersive_{stage}_{int(time.time() * 1000)}.png"
            path = VR_DIAGNOSTICS_DIR / filename
            path.write_bytes(shot["content"])
            return str(path)
        except Exception:
            logger.warning("Could not save diagnostic screenshot for stage=%s", stage, exc_info=True)
            return None

    def _check_white_scene(self, stage_label: str, steps: list[dict]) -> dict:
        """Hardware session 4 item 5: take a post-tap capture and judge
        whether the left eye shows the immersive white scene. Best-effort:
        a capture failure is reported, never raised."""
        shot = self.screenshot_png()
        if shot.get("status") != "ok" or not shot.get("content"):
            steps.append({"step": "post_tap_white_scene_check", "result": "capture_failed", "detail": shot.get("message")})
            return {"white": False, "capture_failed": True, "capture_path": None}
        image = Image.open(BytesIO(shot["content"]))
        result = is_white_scene(image, eye="left")
        path: Optional[str] = None
        try:
            VR_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
            filename = f"enter_immersive_{stage_label}_{int(time.time() * 1000)}.png"
            path = str(VR_DIAGNOSTICS_DIR / filename)
            image.save(path)
        except Exception:
            logger.warning("Could not save post-tap capture", exc_info=True)
        steps.append({"step": "post_tap_white_scene_check", **result, "capture_path": path})
        return {**result, "capture_path": path}

    def _shell_text(self, serial: str, *args: str) -> str:
        """stdout of one ``adb shell`` command (raises on a runner failure)."""
        return self._runner.run(["adb", "-s", serial, "shell", *args]).stdout or ""

    def _establish_display(
        self,
        serial: str,
        steps: list[dict],
        *,
        timeout_s: Optional[float] = None,
        poll_interval_s: Optional[float] = None,
    ) -> dict:
        """After a wake and BEFORE the page is opened: re-send the virtual
        proximity override (the ``prox_close`` broadcast) and wait
        bounded, until the PHYSICAL panel is on.

        Signals (never the screen capture, which sees content only -- a black
        immersive page and an off panel both read as black)

        * ``dumpsys window``: ``Display{#0 state=ON...}`` is the built-in
          10992x1920 panel (#3/#100 are virtual displays and stay OFF);
        * ``dumpsys vrpowermanager``: ``State: HEADSET_MOUNTED`` (a wake first
          passes STANDBY -> WARM_UP; measured on a real capture: state sampled 1 s after each wake) the real wake lit the
          panel within about 1 s, so the 20 s bound is generous and strict).

        A signal that is present and not positive blocks (``not_ready``); at
        least one signal must be positive. If neither signal can be read on
        this firmware the result is ``unreadable`` (no wait) and the caller
        falls back to the capture-based check. Every poll is recorded in
        ``steps``. Never raises."""
        timeout_s = float(getattr(self, "display_establish_timeout_s", DISPLAY_ESTABLISH_TIMEOUT_S)
                          if timeout_s is None else timeout_s)
        poll_interval_s = float(getattr(self, "display_establish_poll_interval_s", DISPLAY_ESTABLISH_POLL_INTERVAL_S)
                                if poll_interval_s is None else poll_interval_s)
        clock = getattr(self, "_display_clock", time.monotonic)
        sleep = getattr(self, "_display_sleep", time.sleep)

        def resend(reason: str) -> None:
            try:
                if reason != "initial":
                    self.force_wake()
                self._shell_text(serial, "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
                steps.append({"step": "display_establish_resend", "reason": reason})
            except Exception as exc:  # noqa: BLE001 -- recorded, the polls decide
                steps.append({"step": "display_establish_resend_error", "reason": reason, "detail": str(exc)})

        resend("initial")
        started = clock()
        polls = 0
        physical: Optional[str] = None
        power: Optional[str] = None
        while True:
            polls += 1
            try:
                physical = parse_physical_display_state(self._shell_text(serial, "dumpsys", "window"))
            except Exception as exc:  # noqa: BLE001
                physical = None
                steps.append({"step": "display_establish_read_error", "source": "dumpsys window", "detail": str(exc)})
            try:
                power = parse_vr_power_state(self._shell_text(serial, "dumpsys", "vrpowermanager"))
            except Exception as exc:  # noqa: BLE001
                power = None
                steps.append({"step": "display_establish_read_error", "source": "dumpsys vrpowermanager", "detail": str(exc)})
            if physical is None and power is None:
                state = "unreadable"
                break
            blocked = (physical is not None and physical != "ON") or (power is not None and power != "HEADSET_MOUNTED")
            if not blocked:
                state = "ready"
                break
            if clock() - started >= timeout_s:
                state = "not_ready"
                break
            if polls % DISPLAY_ESTABLISH_RESEND_EVERY_POLLS == 0:
                resend(f"poll_{polls}")
            sleep(poll_interval_s)
        elapsed = round(clock() - started, 3)
        steps.append({
            "step": "display_establish", "state": state, "polls": polls, "elapsed_s": elapsed,
            "physical_display_state": physical, "vr_power_state": power,
            "signals": "dumpsys window Display #0 state; dumpsys vrpowermanager State (not the screen capture)",
        })
        return {"state": state, "polls": polls, "elapsed_s": elapsed,
                "physical_display_state": physical, "vr_power_state": power}

    def _read_panel_state(self, serial: str, steps: list[dict]) -> dict:
        """One read of the PHYSICAL panel signals (never the capture):
        ``dumpsys window`` Display #0 state and ``dumpsys vrpowermanager``
        State. ``state`` is ``"on"`` (every readable signal positive),
        ``"off"`` (a readable signal is not positive) or ``"unreadable"``
        (neither readable on this firmware: the other confirmation signals
        decide). Recorded in ``steps``. Never raises."""
        physical: Optional[str] = None
        power: Optional[str] = None
        try:
            physical = parse_physical_display_state(self._shell_text(serial, "dumpsys", "window"))
        except Exception as exc:  # noqa: BLE001
            steps.append({"step": "panel_read_error", "source": "dumpsys window", "detail": str(exc)})
        try:
            power = parse_vr_power_state(self._shell_text(serial, "dumpsys", "vrpowermanager"))
        except Exception as exc:  # noqa: BLE001
            steps.append({"step": "panel_read_error", "source": "dumpsys vrpowermanager", "detail": str(exc)})
        if physical is None and power is None:
            state = "unreadable"
        elif (physical is not None and physical != "ON") or (power is not None and power != "HEADSET_MOUNTED"):
            state = "off"
        else:
            state = "on"
        steps.append({
            "step": "panel_state_check", "state": state,
            "physical_display_state": physical, "vr_power_state": power,
        })
        return {"state": state, "physical_display_state": physical, "vr_power_state": power}

    def _check_display_lit(self, stage_label: str, steps: list[dict]) -> dict:
        """Hardware session 5, gap (b): judge whether the headset display is
        LIT (not blank/asleep/off) via a capture -- NEVER brightness, since a
        dim-but-lit passthrough room reads ``mean_brightness`` ~7 (m1's
        capture) and must still count as lit; see ``is_display_lit``.

        Best-effort like ``_check_white_scene``: a capture failure is
        reported, never raised, but is reported as NOT lit (fail closed) so
        the caller does not proceed to open the page on an unconfirmed
        display state."""
        shot = self.screenshot_png()
        if shot.get("status") != "ok" or not shot.get("content"):
            steps.append({"step": "display_lit_check", "result": "capture_failed", "detail": shot.get("message")})
            return {"lit": False, "capture_failed": True, "capture_path": None}
        image = Image.open(BytesIO(shot["content"]))
        result = is_display_lit(image)
        path: Optional[str] = None
        try:
            VR_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
            filename = f"enter_immersive_{stage_label}_{int(time.time() * 1000)}.png"
            path = str(VR_DIAGNOSTICS_DIR / filename)
            image.save(path)
        except Exception:
            logger.warning("Could not save display-lit capture", exc_info=True)
        steps.append({"step": "display_lit_check", **result, "capture_path": path})
        return {**result, "capture_path": path}

    def enter_immersive_verified(
        self,
        url: Optional[str] = None,
        *,
        relaunch: bool = True,
        attempt: int = 1,
        port: Optional[int] = None,
        devtools_port: Optional[int] = None,
        nonce_wait_timeout_s: float = 30.0,
        nonce_poll_interval_s: float = 0.25,
        xr_state_timeout_s: float = 6.0,
        xr_state_poll_interval_s: float = 0.25,
        open_page_reissue_after_s: float = 8.0,
        max_open_page_issues: int = 3,
        page_report_timeout_s: float = 5.0,
        page_report_poll_interval_s: float = 0.25,
        scene_wait_timeout_s: float = 30.0,
        scene_wait_poll_interval_s: float = 0.5,
        allow_browser_recovery: "bool | Callable[[], bool]" = False,
        white_scene_gates: bool = True,
    ) -> dict:
        """
        Hands-off, VERIFIED entry into the immersive (white) WebXR scene
The sequence itself is :meth:`_enter_immersive_verified_once`
        (its docstring lists every step and failure stage); every parameter
        but ``allow_browser_recovery`` is passed to it unchanged.

        Ledger ((b), session 13f) -- the ONE place the
        immersive entry may force-stop the headset browser, a narrow, explicit
        exception to

        * only when the attempt failed at stage ``page_not_loaded`` with an
          UNRESPONSIVE page (the page was fetched, then DevTools
          ``Runtime.evaluate`` never answered: ``page_unresponsive``), and only
          on a fresh launch (``url`` and ``relaunch``), so there is a page to
          re-open;
        * only when ``allow_browser_recovery`` says so. It defaults to False
          (safe: no caller gets a force-stop without asking, and its result is
          the single attempt's, unchanged). A callable is
          evaluated at the moment of the force-stop, so a caller can pass a
          live "nothing is recording" check (:func:`run_recording_in_progress`).
          The browser is NEVER force-stopped while a Run is recording (from
          its SD open to its SD close). Callers: the headset response check
          (``vr.refresh_response_check``) passes a live check; every other
          caller (flight-deck button, sandbox, Diagnostics, the Run's own
          entry, which happens after the Run's SD open) passes nothing;
        * then: ``am force-stop com.oculus.browser`` ONCE (``browser_force_stop``
          step, timestamped; the ADB command log records it too), one
          re-entry (``browser_recovery_reentry``), and on a second failure the
          result fails closed with that attempt's own stage and a plain-words
          message (what happened, what the operator should do).

        The result carries ``browser_recovery`` whenever recovery was
        considered: ``attempted``, ``recovered``, ``force_stopped_at``,
        ``refused_reason``. Runs on the caller's thread (every caller already
        offloads this blocking method from the event loop). Never raises.
        """
        kwargs = dict(
            port=port,
            devtools_port=devtools_port,
            nonce_wait_timeout_s=nonce_wait_timeout_s,
            nonce_poll_interval_s=nonce_poll_interval_s,
            xr_state_timeout_s=xr_state_timeout_s,
            xr_state_poll_interval_s=xr_state_poll_interval_s,
            open_page_reissue_after_s=open_page_reissue_after_s,
            max_open_page_issues=max_open_page_issues,
            page_report_timeout_s=page_report_timeout_s,
            page_report_poll_interval_s=page_report_poll_interval_s,
            scene_wait_timeout_s=scene_wait_timeout_s,
            scene_wait_poll_interval_s=scene_wait_poll_interval_s,
            white_scene_gates=white_scene_gates,
        )
        first = self._enter_immersive_verified_once(url, relaunch=relaunch, attempt=attempt, **kwargs)
        if not (
            first.get("stage") == "page_not_loaded"
            and first.get("page_unresponsive")
            and url
            and relaunch
            and (allow_browser_recovery is True or callable(allow_browser_recovery))
        ):
            # Not this failure shape, or a caller that did not opt in: the
            # result is exactly the single attempt's, untouched.
            return first

        steps = list(first.get("steps") or [])
        refused_reason = self._browser_recovery_refused_reason(allow_browser_recovery)
        if refused_reason is not None:
            logger.warning("[browser-recovery] page unresponsive; browser NOT force-stopped: %s", refused_reason)
            steps.append({
                "step": "browser_recovery_refused",
                "at": datetime.now(timezone.utc).isoformat(),
                "reason": refused_reason,
            })
            return {
                **first,
                "message": (
                    "The experiment page on the headset loaded but stopped responding. "
                    f"The headset browser was not restarted, because {refused_reason}. "
                    "Let the current Run finish or stop it; then Disconnect and Connect the "
                    "headset again (this restarts its browser) and try again. "
                    f"Detail: {first.get('message')}"
                ),
                "steps": steps,
                "browser_recovery": {
                    "attempted": False, "recovered": False,
                    "force_stopped_at": None, "refused_reason": refused_reason,
                },
            }

        stopped_at = datetime.now(timezone.utc).isoformat()
        logger.warning("[browser-recovery] page unresponsive; force-stopping the headset browser once at %s",
                       stopped_at)
        stop_result = self.stop_browser()
        steps.append({"step": "browser_force_stop", "at": stopped_at, "result": _strip_dict(stop_result)})
        if stop_result.get("status") != "ok":
            return {
                **first,
                "message": (
                    "The experiment page on the headset loaded but stopped responding, and "
                    "the headset browser could not be restarted "
                    f"({stop_result.get('message') or 'no detail returned'}). "
                    "Disconnect and Connect the headset again, then try again; if it fails "
                    "again, restart the headset."
                ),
                "steps": steps,
                "browser_recovery": {
                    "attempted": True, "recovered": False,
                    "force_stopped_at": None, "refused_reason": None,
                },
            }

        second = self._enter_immersive_verified_once(url, relaunch=True, attempt=attempt, **kwargs)
        logger.info("[browser-recovery] re-entry after the force-stop: status=%s stage=%s",
                    second.get("status"), second.get("stage"))
        steps.append({
            "step": "browser_recovery_reentry",
            "at": datetime.now(timezone.utc).isoformat(),
            "status": second.get("status"),
            "stage": second.get("stage"),
        })
        steps.extend(second.get("steps") or [])
        recovered = immersive_entry_confirmed(second)
        combined = {
            **second,
            "steps": steps,
            "browser_recovery": {
                "attempted": True, "recovered": recovered,
                "force_stopped_at": stopped_at, "refused_reason": None,
            },
        }
        if recovered:
            return combined
        if second.get("stage") == "page_not_loaded":
            combined["message"] = (
                "The experiment page on the headset loaded but stopped responding. The "
                "headset browser was restarted once and the page stopped responding again, "
                "so the headset was not used. Disconnect and Connect the headset again, then "
                "try again; if it fails again, restart the headset. "
                f"Detail: {second.get('message')}"
            )
        else:
            combined["message"] = (
                "The experiment page on the headset stopped responding; the headset browser "
                "was restarted once, and the second try then failed: "
                f"{second.get('message')} Disconnect and Connect the headset again, then try again."
            )
        return combined

    @staticmethod
    def _browser_recovery_refused_reason(allow: "bool | Callable[[], bool]") -> Optional[str]:
        """``None`` when a browser force-stop is allowed now, else why not (plain words)."""
        if callable(allow):
            try:
                allowed = bool(allow())
            except Exception:  # noqa: BLE001 -- a failed check never allows a force-stop
                logger.warning("[browser-recovery] the recording check raised", exc_info=True)
                return "it could not be confirmed that no Run is recording"
            return None if allowed else "a Run is recording"
        return None if allow is True else "this caller does not allow a browser restart"

    def _enter_immersive_verified_once(
        self,
        url: Optional[str] = None,
        *,
        relaunch: bool = True,
        attempt: int = 1,
        port: Optional[int] = None,
        devtools_port: Optional[int] = None,
        nonce_wait_timeout_s: float = 30.0,
        nonce_poll_interval_s: float = 0.25,
        xr_state_timeout_s: float = 6.0,
        xr_state_poll_interval_s: float = 0.25,
        open_page_reissue_after_s: float = 8.0,
        max_open_page_issues: int = 3,
        page_report_timeout_s: float = 5.0,
        page_report_poll_interval_s: float = 0.25,
        scene_wait_timeout_s: float = 30.0,
        scene_wait_poll_interval_s: float = 0.5,
        white_scene_gates: bool = True,
    ) -> dict:
        """
        Hands-off, VERIFIED entry into the immersive (white) WebXR scene --
         (operator).

        This is the ONE sequence the flight-deck button
        (``POST /api/quest/enter_immersive``), the sandbox launch
        (``eeg/routes_sandbox.py``), Diagnostics and the calibration/
        experiment path (``launch_and_enter_immersive`` -> ``eeg/app_runtime/
        protocol_bridge.py`` -> ``eeg/protocol_execution/conductor.py``) all
        use. It never claims success from a tap alone -- there IS no tap any
        more. The blind ADB taps and the capture-located tap that preceded it
        (retired from every live path) were deleted before the freeze
        (P3 cluster 3, Q3); two of
        their helpers -- ``_check_white_scene`` and
        ``_save_diagnostic_screenshot`` -- are kept and reused below.

        Proven against the real Quest 2
        (``docs/coordination/hardware_session_4/EVIDENCE.md``, last
        sections; ``logs/reference_cdp_immersive.py`` is the reference this
        productionises) the Oculus Browser's "Allow... to open immersive
        experiences?" permission is PER ORIGIN including the port, and ADB
        ``input tap`` cannot reach a 2D browser panel on this Quest OS at
        all (no window has input focus) -- only a DevTools-delivered
        trusted gesture (``userGesture: true`` on ``Runtime.evaluate``)
        reliably enters immersive.

        The sequence:

        1. NO power or Guardian handling here: the headset was prepared
           once at connect (:class:`vr.quest_preparation.QuestPreparation`)
           and stays prepared through every Run; this sequence neither
           applies nor restores it, and no longer taps the Guardian
           "continue without tracking" dialog per entry -- a visible
           tracking dialog is reported by ``QuestPreparation.verify``.
        2. (removed with step 1)
        3. ``adb reverse tcp:<DEVTOOLS_FIXED_ORIGIN_PORT> tcp:<host app
           port>`` -- the headset ALWAYS opens the app at
           ``http://127.0.0.1:8000`` (``DEVTOOLS_FIXED_ORIGIN_PORT``),
           tunnelled to wherever the app actually listens
           (``port``/``EEG_PORT``/8000). This origin is part of the setup
           identity and never changes.
        4. rewrite ``url`` to that fixed origin (``_rewrite_to_fixed_
           origin``) and embed a per-attempt nonce (``_imm_nonce``) in it --
           the ONLY freshness proof this sequence trusts.
        5. ``adb forward tcp:<devtools_port>
           localabstract:chrome_devtools_remote`` (``_devtools_forward``) --
           the DevTools socket. Removed again in ``finally`` (step 12).
        5a. (if ``url`` and ``relaunch``) verify
            the display is actually LIT via a capture (``_check_display_lit``
            / ``is_display_lit``) BEFORE touching the browser at all. "Lit"
            is never a brightness gate (a dim-but-lit passthrough room read
            ``mean_brightness=6.9`` in manual pass m1 and still counts) --
            only a near-all-zero-pixel capture (asleep/off display) fails
            this, with stage ``"display_not_lit"``. keep-awake alone is not
            enough evidence that it actually took.
        5b. (if ``url`` and ``relaunch``, follow-up
            REVISED -- see manual passes
            ``data/hardware_session_5/manual_m{1,3,4,5}.log``)
            ``devtools.close_tabs_by_origin(REQUIRED_ORIGIN)`` closes
            every tab already open at the fixed origin BEFORE the new one
            is opened, so a stale tab left over from a prior attempt
            cannot later be mistaken for this attempt's fresh tab --
            **but ONLY when it is guaranteed not to empty the browser**,
            i.e. only when at least one currently open tab is at a
            DIFFERENT origin (that tab stays open, keeping the browser
            warm). If enumeration raises ``DevToolsError``, or every
            currently open tab (if any) is already at the fixed origin,
            this step is skipped entirely (``close_tabs_by_origin_skipped``)
            -- closing every tab, or force-stopping the browser to recover
            from a failed enumeration, both make the very next ``am start``
            below land on the Oculus Browser's New Tab page instead of
            navigating (manual passes m1/m3/m4); the browser is NEVER
            force-stopped anywhere in this sequence any more (the one
            exception, ledger, is the opt-in recovery in the public
            wrapper :meth:`enter_immersive_verified`, AFTER this sequence has
            failed at ``page_not_loaded`` with an unresponsive page).
        6. (if ``url`` and ``relaunch``) ``devtools.open_page(url)`` (``am
           start``), then wait (bounded, ``nonce_wait_timeout_s``, default
           30s) for a browser tab whose URL carries this attempt's nonce to
           appear (``devtools.list_tabs``) -- this is the ONLY freshness
           proof: the previous dumpsys-intent staleness check is dropped,
           since the nonce'd tab itself already proves navigation happened.
           A refused/reset DevTools connection is logged
           (``list_tabs_error``) and retried within the same bound, never
           treated as an immediate failure. Gap (c) point 3
           (correction) a cold or tab-less browser can swallow the FIRST
           ``am start`` and show only its New Tab page for the whole wait
           (manual pass m4) -- the first intent warms the browser, and a
           re-issued one then navigates (manual pass m5). If no nonce tab
           has appeared after ``open_page_reissue_after_s`` (default 8s),
           the SAME ``open_page(url)`` call is re-issued
           (``open_page_reissue``), bounded to ``max_open_page_issues``
           total issues (default 3).
        7. ``devtools.close_stale_tabs(nonce)`` -- closes every OTHER open
           page tab, so the Enter/state calls below cannot land on a stale
           one.
        8. ``devtools.enter_immersive(nonce)`` -- the trusted gesture. A
           failure whose error text looks like a pending permission prompt
           (``_looks_like_permission_prompt``) is reported with stage
           ``"permission_prompt"``; any other failure is
           ``"no_xr_session"``.
        9. ``devtools.xr_state(nonce)`` must report a session with a
           positive ``frameRate`` (bounded poll, ``xr_state_timeout_s``).
        9a. the page's own server report
            (``get_page_report``) is now REQUIRED, not best-effort: a
            bounded poll (``page_report_timeout_s``) waits for a fresh,
            matching report; if none arrives, the attempt fails with stage
            ``"page_report_missing"`` even though the DevTools channel
            itself already reported a session -- the DevTools-reported
            session is authoritative for the trusted gesture, but the
            page's own report is the independent second signal this gap
            requires before the attempt counts as verified.
        9b. a post-entry capture must read as the white immersive scene
            (``_check_white_scene``).
        10. otherwise a named failure stage with plain-English text,
            including the page's own XR error text where available:
            ``device_not_found`` / ``reverse_port_failed`` /
            ``devtools_forward_failed`` / ``display_not_lit`` /
            ``browser_launch_failed`` / ``stale_page`` /
            ``permission_prompt`` / ``no_xr_session`` / ``no_refresh_rate`` /
            ``page_report_missing`` / ``scene_not_white`` / ``page_not_loaded``
            (``a-scene`` not loaded within ``scene_wait_timeout_s``).
        11. remove the DevTools forward (``finally``).

        Never raises: a failure returns ``status`` != ``"ok"`` with the
        steps taken.
        """
        steps: list[dict] = []
        devtools_forward_active = False
        serial: Optional[str] = None
        devtools_port_value = int(devtools_port or DEFAULT_DEVTOOLS_HOST_PORT)
        result: dict = {
            "status": "error",
            "stage": "unexpected",
            "message": "enter_immersive_verified did not complete.",
            "steps": steps,
        }
        try:
            device = self._authorized_device()
            if device is None:
                result = {
                    "status": "error",
                    "stage": "device_not_found",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                    "steps": steps,
                }
                return result
            serial = device["serial"]

            # A retry of an entry that already opened this Run's page keeps
            # that page's report (the page stops re-posting once it is
            # immersive); any other attempt starts with none.
            retry_of_opened_page = bool(url) and not relaunch
            if not (retry_of_opened_page and self._entry_page_nonce):
                self.clear_page_report()
            if relaunch:
                self._entry_page_nonce = None
            # a new attempt starting invalidates whatever needle a
            # PRIOR successful attempt recorded -- this attempt has not yet
            # proven anything, so no caller of `set_page_refresh_rate` with
            # no explicit needle should be able to reuse the old one while
            # this attempt is still in flight (and it stays cleared if this
            # attempt itself fails; see the `finally` block below).
            self._immersive_needle = None
            nonce = f"{int(time.time() * 1000)}-{max(1, attempt)}"
            host_port = int(port or os.getenv("EEG_PORT") or DEVTOOLS_FIXED_ORIGIN_PORT)
            fixed_url: Optional[str] = None
            if url:
                fixed_url = _with_query_param(_rewrite_to_fixed_origin(url, DEVTOOLS_FIXED_ORIGIN_PORT), "_imm_nonce", nonce)

            logger.info(
                "[immersive-verified] starting on %s (relaunch=%s, attempt=%d, url=%s)",
                serial, relaunch, attempt, fixed_url[:80] if fixed_url else "None",
            )

            reverse_result = self.reverse_port(DEVTOOLS_FIXED_ORIGIN_PORT, host_port=host_port)
            steps.append({"step": "reverse_port", "result": _strip_dict(reverse_result)})
            if reverse_result.get("status") != "ok":
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "reverse_port_failed",
                    "message": "USB reverse tunnel to the fixed origin (127.0.0.1:8000) failed.",
                    "serial": serial,
                    "steps": steps,
                })
                return result

            forward_result = self._devtools_forward(serial, devtools_port_value)
            steps.append({"step": "devtools_forward", "result": forward_result})
            if forward_result.get("status") != "ok":
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "devtools_forward_failed",
                    "message": "Could not forward the Oculus Browser DevTools socket over USB.",
                    "serial": serial,
                    "steps": steps,
                })
                return result
            devtools_forward_active = True

            devtools = self._devtools_client(serial, devtools_port_value)

            # Panel establishment from this Run's entry (kept across retries of
            # the same page; reset by a relaunch). Used by the post-entry
            # unreadable-panel decision below.
            pre_open_display: Optional[dict] = self._entry_display_establishment
            if fixed_url and relaunch:
                self._entry_display_establishment = None
                pre_open_display = None
                # Hardware session 5, gap (b): PROVE the display is lit
                # BEFORE touching the browser at all. keep-awake being
                # *applied* is not evidence it actually *took* -- a capture
                # is. Never a brightness gate: see `is_display_lit`.
                establishment = self._establish_display(serial, steps)
                pre_open_display = {"state": establishment["state"]}
                self._entry_display_establishment = pre_open_display
                if establishment["state"] == "not_ready":
                    return self._emulator_marker({
                        "status": "error",
                        "stage": "display_not_established",
                        "message": (
                            "The headset display did not come on after the wake: the physical "
                            f"panel reads {establishment['physical_display_state'] or 'unknown'} and the "
                            f"headset power state reads {establishment['vr_power_state'] or 'unknown'} "
                            f"after {establishment['polls']} checks over {establishment['elapsed_s']:g}s "
                            "(the proximity override was re-sent). Check the headset is on and "
                            "worn-state is simulated, then try again."
                        ),
                        "serial": serial,
                        "steps": steps,
                    })
                lit_check = self._check_display_lit("pre_open", steps)
                if not lit_check.get("lit") and establishment["state"] == "ready":
                    # A black capture is CONTENT (e.g. an idle immersive page),
                    # not a dark panel: the panel signals say it is on.
                    steps.append({
                        "step": "display_lit_check_overridden",
                        "reason": "capture is dark but the physical panel reads ON/HEADSET_MOUNTED; "
                                  "a capture shows content only",
                    })
                elif not lit_check.get("lit"):
                    result = self._emulator_marker({
                        "status": "error",
                        "stage": "display_not_lit",
                        "message": (
                            "The headset display does not appear to be lit "
                            "(a near-blank capture) before attempting to "
                            "open the page. the headset preparation may not have taken "
                            "effect, or the headset is asleep/off."
                        ),
                        "serial": serial,
                        "steps": steps,
                        "screenshot_path": lit_check.get("capture_path"),
                    })
                    return result

                # Hardware session 5, gap (c), REVISED (correction on
                # top of the original brief, from manual passes m1/m3/m4/m5
                # `data/hardware_session_5/manual_m{1,3,4,5}.log`)
                # `am start` only navigates a browser that is ALREADY warm
                # with at least one open tab. Force-stopping the browser
                # (cold-starting it) OR closing its LAST open tab both make
                # the very next `am start` land on the New Tab page
                # (`chrome://panel-app-nav/ntp`) instead of navigating (m1,
                # m3, m4); only a warm browser with an existing tab left
                # open navigates on `am start` (m5). So:
                #   * the browser is NEVER force-stopped in this path any
                #     more -- no fallback either, on any error shape;
                #   * `close_tabs_by_origin` runs ONLY when it is GUARANTEED
                #     not to empty the browser, i.e. only when at least one
                #     currently open tab is at a DIFFERENT origin (that tab
                #     stays open, keeping the browser warm, while the stale
                #     same-origin tabs are cleared). If enumeration raises,
                #     or every open tab (if any) is already at the fixed
                #     origin, this step is skipped entirely -- closing them
                #     would risk emptying the browser, and the nonce-wait's
                #     own bounded `am start` re-issue below (point 3) is
                #     what recovers from a browser that turns out to be
                #     cold or tab-less regardless.
                try:
                    preopen_tabs = devtools.list_tabs()
                except DevToolsError as exc:
                    preopen_tabs = None
                    steps.append({"step": "preopen_list_tabs_error", "detail": str(exc)})

                def _tab_origin(tab_url: str) -> str:
                    parts = urlsplit(tab_url)
                    return f"{parts.scheme}://{parts.netloc}"

                if preopen_tabs:
                    non_origin_tabs = [tab for tab in preopen_tabs if _tab_origin(tab.url) != REQUIRED_ORIGIN]
                    if non_origin_tabs:
                        # (review) `close_tabs_by_origin`
                        # re-enumerates via its own `list_tabs` call, which can
                        # raise `DevToolsError` on a transport error (forward
                        # torn down, socket refused) exactly like the pre-open
                        # enumeration above -- this device has recorded DevTools
                        # refusing connections. Catch it the same way every other
                        # call site in this method does: log a named step and
                        # continue to `open_page` with no force-stop, rather than
                        # letting it fall through to the generic `except
                        # Exception` -> stage "unexpected" at the bottom of this
                        # method.
                        try:
                            preopen_close_result = devtools.close_tabs_by_origin(REQUIRED_ORIGIN)
                            steps.append({"step": "close_tabs_by_origin", "result": preopen_close_result})
                        except DevToolsError as exc:
                            steps.append({"step": "close_tabs_by_origin_error", "detail": str(exc)})
                    else:
                        steps.append({
                            "step": "close_tabs_by_origin_skipped",
                            "reason": "every open tab is already at the fixed origin; closing them would empty the browser",
                        })
                elif preopen_tabs is not None:
                    steps.append({
                        "step": "close_tabs_by_origin_skipped",
                        "reason": "no tabs are currently open; nothing to close and closing would not help",
                    })

                open_result = devtools.open_page(fixed_url)
                steps.append({"step": "open_page", "result": open_result, "attempt": 1})
                if open_result.get("status") != "ok":
                    result = self._emulator_marker({
                        "status": "error",
                        "stage": "browser_launch_failed",
                        "message": "Browser launch failed; cannot enter immersive.",
                        "serial": serial,
                        "steps": steps,
                    })
                    return result

            active_needle: Optional[str] = None
            if fixed_url and relaunch:
                # Step 6 (second half) wait for a tab carrying THIS
                # attempt's nonce -- the ONLY freshness proof (replaces the
                # dumpsys-intent staleness check).
                #
                # Gap (c) point 3 (correction) a cold or tab-less
                # browser can swallow the FIRST `am start` intent and show
                # only the New Tab page for the whole wait (m4) -- the first
                # intent warms the browser, and a re-issued one then
                # navigates (m5's own second implicit "am start" via a
                # fresh nonce would have worked the same way). So if no
                # nonce tab has appeared after `open_page_reissue_after_s`,
                # the SAME `open_page(fixed_url)` call is re-issued, bounded
                # to `max_open_page_issues` total issues (default 3).
                found_tab = False
                issues_sent = 1
                next_reissue_at = time.monotonic() + open_page_reissue_after_s
                deadline = time.monotonic() + nonce_wait_timeout_s
                while time.monotonic() < deadline:
                    try:
                        # (review) pass this loop's own
                        # `deadline` through so each `list_tabs` call's HTTP
                        # timeout is capped by what's actually left of the
                        # bound, rather than always using the client's own
                        # fixed 10s timeout -- without this, one iteration
                        # could overshoot `nonce_wait_timeout_s` by up to
                        # about that much.
                        if any(nonce in tab.url for tab in devtools.list_tabs(deadline=deadline)):
                            found_tab = True
                            break
                    except DevToolsError as exc:
                        steps.append({"step": "list_tabs_error", "detail": str(exc)})
                    if time.monotonic() >= next_reissue_at and issues_sent < max_open_page_issues:
                        issues_sent += 1
                        reissue_result = devtools.open_page(fixed_url)
                        steps.append({"step": "open_page_reissue", "attempt": issues_sent, "result": reissue_result})
                        next_reissue_at = time.monotonic() + open_page_reissue_after_s
                    time.sleep(nonce_poll_interval_s)
                steps.append({
                    "step": "wait_for_fresh_tab",
                    "found": found_tab,
                    "nonce": nonce,
                    "open_page_issues": issues_sent,
                })
                if found_tab:
                    active_needle = nonce
                    self._entry_page_nonce = nonce
            elif retry_of_opened_page:
                # A retry re-confirms the page THIS Run's entry opened --
                # never "the newest vr.html tab", which could be a previous
                # Run's.
                entry_nonce = self._entry_page_nonce
                try:
                    tabs = devtools.list_tabs()
                except DevToolsError as exc:
                    tabs = []
                    steps.append({"step": "list_tabs_error", "detail": str(exc)})
                if entry_nonce and any(entry_nonce in getattr(tab, "url", "") for tab in tabs):
                    active_needle = entry_nonce
                steps.append({
                    "step": "reconfirm_entry_page",
                    "found": active_needle is not None,
                    "page_nonce": entry_nonce,
                })
            else:
                # THIS attempt never opened the
                # page (no `url`, or `relaunch=False` with no prior
                # nonce'd launch -- the flight-deck button and the
                # Quest-Link recovery retry are both this shape). There is
                # therefore no nonce to wait for; waiting for one always
                # ended `stale_page`, whatever was actually on screen.
                # Fall back to the newest already-open tab at the fixed
                # origin's /vr.html and a needle derived from ITS own query
                # string (see `_select_fallback_vr_tab_needle`).
                try:
                    tabs = devtools.list_tabs()
                except DevToolsError as exc:
                    tabs = []
                    steps.append({"step": "list_tabs_error", "detail": str(exc)})
                active_needle = _select_fallback_vr_tab_needle(tabs)
                steps.append({
                    "step": "select_fallback_vr_tab",
                    "found": active_needle is not None,
                    "needle": active_needle,
                })

            if active_needle is None:
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "stale_page",
                    "message": (
                        f"No browser tab carrying this attempt's nonce appeared within "
                        f"{nonce_wait_timeout_s:g}s; the page may not have navigated."
                    ) if (fixed_url and relaunch) else (
                        "The page this Run opened is no longer open in the headset browser, so "
                        "it cannot be re-confirmed (an older tab is never taken instead)."
                    ) if retry_of_opened_page else (
                        "No already-open browser tab at the fixed origin's /vr.html could be "
                        "identified (with a needle-shaped query value) to re-confirm."
                    ),
                    "serial": serial,
                    "steps": steps,
                    "screenshot_path": self._save_diagnostic_screenshot("stale_page"),
                })
                return result

            try:
                close_result = devtools.close_stale_tabs(active_needle)
                steps.append({"step": "close_stale_tabs", "result": close_result})
            except DevToolsError as exc:
                steps.append({"step": "close_stale_tabs_error", "detail": str(exc)})

            # The tab URL carrying the nonce appears as soon as the browser
            # navigates, before the page has loaded: calling enterVR then
            # returns "no a-scene" (seen live). Wait, bounded, for
            # the a-scene to exist and report loaded first.
            scene_wait = devtools.wait_for_scene(
                active_needle,
                timeout_s=scene_wait_timeout_s,
                poll_interval_s=scene_wait_poll_interval_s,
            )
            steps.append({
                "step": "wait_for_scene",
                "ready": bool(scene_wait.get("ready")),
                "unresponsive": _scene_wait_unresponsive(scene_wait) if not scene_wait.get("ready") else False,
                "detail": scene_wait.get("error"),
            })
            if not scene_wait.get("ready"):
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "page_not_loaded",
                    "message": (
                        f"the experiment page did not finish loading in {scene_wait_timeout_s:g} s "
                        f"({scene_wait.get('error') or 'no detail returned'})."
                    ),
                    # Ledger: the page was fetched but never answered
                    # DevTools -- the one shape the wrapper's browser
                    # recovery acts on.
                    "page_unresponsive": _scene_wait_unresponsive(scene_wait),
                    "serial": serial,
                    "steps": steps,
                    "screenshot_path": self._save_diagnostic_screenshot("page_not_loaded"),
                })
                return result

            try:
                enter_result = devtools.enter_immersive(active_needle)
            except DevToolsError as exc:
                enter_result = {"ok": False, "error": str(exc)}
            steps.append({"step": "enter_immersive", "result": enter_result})

            if not enter_result.get("ok"):
                error_text = str(enter_result.get("error") or "")
                stage = "permission_prompt" if _looks_like_permission_prompt(error_text) else "no_xr_session"
                result = self._emulator_marker({
                    "status": "error",
                    "stage": stage,
                    "message": f"The page's enterVR() call did not succeed: {error_text or 'no detail returned'}.",
                    "serial": serial,
                    "steps": steps,
                    "screenshot_path": self._save_diagnostic_screenshot(stage),
                })
                return result

            xr_state: dict = {}
            deadline = time.monotonic() + xr_state_timeout_s
            while time.monotonic() < deadline:
                try:
                    xr_state = devtools.xr_state(active_needle)
                except DevToolsError as exc:
                    xr_state = {"session": False, "frameRate": None, "error": str(exc)}
                if xr_state.get("session") and xr_state.get("frameRate"):
                    break
                time.sleep(xr_state_poll_interval_s)
            steps.append({"step": "xr_state", "result": xr_state})

            if not xr_state.get("session"):
                error_text = str(xr_state.get("error") or "")
                stage = "permission_prompt" if _looks_like_permission_prompt(error_text) else "no_xr_session"
                result = self._emulator_marker({
                    "status": "error",
                    "stage": stage,
                    "message": (
                        f"No WebXR session was reported within {xr_state_timeout_s:g}s "
                        f"after the enter gesture."
                    ),
                    "serial": serial,
                    "steps": steps,
                    "screenshot_path": self._save_diagnostic_screenshot(stage),
                })
                return result

            if not xr_state.get("frameRate"):
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "no_refresh_rate",
                    "message": "A WebXR session started but no positive refresh rate was reported.",
                    "serial": serial,
                    "steps": steps,
                    "screenshot_path": self._save_diagnostic_screenshot("no_refresh_rate"),
                })
                return result

            # The page's own server report is REQUIRED: the DevTools channel
            # (`xr_state` above) is the trusted-gesture channel, but a
            # session report that never reaches the page's own HTTP
            # self-report is a real, independent failure. It must name THIS
            # Run's page load: the nonce this attempt put in the URL, or, on
            # a retry of the same entry, the nonce of the page that entry
            # opened. A report from any other tab (a previous Run's) is never
            # confirmation. Only the flight-deck re-confirm of whatever page
            # is already open (no URL given) has no nonce to compare.
            expected_nonce: Optional[str] = (
                nonce if (fixed_url and relaunch)
                else (self._entry_page_nonce if retry_of_opened_page else None)
            )
            page_report: Optional[dict] = None
            page_report_mismatch: Optional[dict] = None
            page_report_deadline = time.monotonic() + page_report_timeout_s
            while time.monotonic() < page_report_deadline:
                candidate = self.get_page_report()
                if candidate and candidate.get("xr_session_state") == "started":
                    if expected_nonce is None or candidate.get("attempt_nonce") == expected_nonce:
                        page_report = candidate
                        break
                    page_report_mismatch = candidate
                time.sleep(page_report_poll_interval_s)
            page_report_fresh = page_report is not None
            steps.append({
                "step": "page_report_check",
                "fresh": page_report_fresh,
                "expected_page_nonce": expected_nonce,
                "report": page_report if page_report_fresh else page_report_mismatch,
            })

            if not page_report_fresh:
                if page_report_mismatch is not None:
                    message = (
                        "The DevTools channel reported a started WebXR "
                        "session with a positive refresh rate, but the "
                        "page's own server report came from a different "
                        f"page load (report page id {page_report_mismatch.get('attempt_nonce')!r}, "
                        f"this Run's page id {expected_nonce!r}) within "
                        f"{page_report_timeout_s:g}s, so it is not this Run's page. "
                        "Both signals are required."
                    )
                else:
                    message = (
                        "The DevTools channel reported a started WebXR "
                        "session with a positive refresh rate, but this Run's "
                        "page never reported in within "
                        f"{page_report_timeout_s:g}s. Both signals are "
                        "required."
                    )
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "page_report_missing",
                    "message": message,
                    "serial": serial,
                    "steps": steps,
                    "refresh_rate_hz": xr_state.get("frameRate"),
                })
                return result

            # The physical panel must still be ON: read the panel
            # signals, not the capture.
            panel = self._read_panel_state(serial, steps)
            if panel["state"] != "on":
                # A panel seen OFF (or unreadable) after entry in this attempt
                # must never be papered over by the pre-open "ready" cached
                # from an earlier read on a retry of the same Run entry.
                # (This attempt's own decision below still uses the local
                # pre_open_display read before this point.)
                self._entry_display_establishment = {"state": panel["state"]}
            if panel["state"] == "off":
                result = self._emulator_marker({
                    "status": "error",
                    "stage": "panel_not_on",
                    "message": (
                        "A WebXR session is running, but the physical panel is not on: it reads "
                        f"{panel['physical_display_state'] or 'unknown'} and the headset power state "
                        f"reads {panel['vr_power_state'] or 'unknown'}."
                    ),
                    "serial": serial,
                    "steps": steps,
                    "refresh_rate_hz": xr_state.get("frameRate"),
                })
                return result

            white_scene = self._check_white_scene("post_enter", steps)
            if not white_scene.get("white"):
                if (
                    not white_scene_gates
                    and panel["state"] == "unreadable"
                    and (pre_open_display or {}).get("state") != "ready"
                ):
                    # Experiment Runs: a black capture cannot tell a black
                    # protocol page from an off panel, so the panel signals
                    # decide. Here they cannot be read now AND were not proven
                    # on before the page was opened, so nothing says the panel
                    # is lit: fail closed rather than confirm on the XR session
                    # and page report alone.
                    return self._emulator_marker({
                        "status": "error",
                        "stage": "panel_unreadable",
                        "message": (
                            "A WebXR session is running and the page reported in, but the physical "
                            "panel state could not be read (before or after entry) and the capture is "
                            "dark, so the headset cannot be confirmed lit."
                        ),
                        "serial": serial,
                        "steps": steps,
                        "screenshot_path": white_scene.get("capture_path"),
                        "refresh_rate_hz": xr_state.get("frameRate"),
                    })
                if white_scene_gates:
                    result = self._emulator_marker({
                        "status": "error",
                        "stage": "scene_not_white",
                        "message": "The immersive scene did not read as white after entry was confirmed.",
                        "serial": serial,
                        "steps": steps,
                        "screenshot_path": white_scene.get("capture_path"),
                        "refresh_rate_hz": xr_state.get("frameRate"),
                    })
                    return result
                # Experiment Runs: the capture is evidence only. A
                # black capture is a black protocol page (it stays black
                # until its first white condition) or an off panel; the
                # panel, XR session and page report above already decided.
                if panel["state"] == "unreadable":
                    # The panel was proven ON just before the page was opened
                    # (establishment "ready"), so a panel that cannot be read
                    # now is accepted on the XR session + this Run's page
                    # report. Recorded so the trace says so.
                    steps.append({
                        "step": "panel_unreadable_confirmation_relied_on_pre_open",
                        "note": "panel could not be read after entry; it was proven ON before the page "
                                "was opened, and the XR session and this Run's page report confirmed",
                    })
                steps.append({
                    "step": "scene_capture_not_white_recorded",
                    "note": "capture is evidence only for Runs: black means a black page or an off panel; "
                            "the panel state, XR session and this Run's page report decide",
                })
            elif panel["state"] == "unreadable":
                steps.append({
                    "step": "panel_unreadable_confirmation_relied_on_capture",
                    "note": "panel could not be read after entry; the post-entry capture is white, "
                            "which is evidence of a lit panel, and the XR session and page report confirmed",
                })

            # this is the ONE point a needle is recorded -- a
            # verified "ok" outcome, using the exact needle the trusted
            # gesture and xr_state poll above were run against, not the
            # nonce this attempt started with (they can differ on the
            # fallback/no-relaunch path; see `_select_fallback_vr_tab_needle`
            # above).
            self._immersive_needle = active_needle
            result = self._emulator_marker({
                "status": "ok",
                # The conductor (and the Pre-run Headset immersive check)
                # confirm an entry via immersive_entry_confirmed: status ok
                # AND stage "verified". Without this key a real success was
                # never confirmed.
                "stage": "verified",
                "message": (
                    "Verified immersive entry via the DevTools trusted gesture: a "
                    "WebXR session started with a positive refresh rate, and the "
                    "post-entry capture shows the white immersive scene."
                    if white_scene_gates
                    else "Verified immersive entry via the DevTools trusted gesture: the panel "
                    "state, the VR session (with a positive refresh rate) and this Run's page "
                    "report confirmed it."
                ),
                "serial": serial,
                "refresh_rate_hz": xr_state.get("frameRate"),
                "page_report_fresh": page_report_fresh,
                "panel_state": panel["state"],
                "steps": steps,
            })
            return result
        except FileNotFoundError:
            result = {"status": "error", "stage": "adb_missing", "message": "ADB is not installed or not in PATH.", "steps": steps}
            return result
        except subprocess.CalledProcessError as exc:
            result = {
                "status": "error",
                "stage": "adb_command_failed",
                "message": "ADB verified immersive entry failed.",
                "details": exc.stderr,
                "steps": steps,
            }
            return result
        except Exception as exc:
            logger.error("[immersive-verified] unexpected error: %s", exc, exc_info=True)
            result = {"status": "error", "stage": "unexpected", "message": str(exc), "steps": steps}
            return result
        finally:
            if devtools_forward_active and serial:
                remove_result = self._devtools_forward_remove(serial, devtools_port_value)
                steps.append({"step": "devtools_forward_removed", "result": remove_result})
            # a failed attempt never leaves a needle recorded --
            # do this explicitly (not only via the next attempt's own
            # clear-on-start above) so a caller of `set_page_refresh_rate`
            # in between two attempts sees the fail-closed error rather than
            # a needle from an attempt that did not actually succeed.
            if result.get("status") != "ok":
                self._immersive_needle = None

    def launch_and_enter_immersive(
        self,
        url: Optional[str] = None,
        *,
        relaunch: bool = True,
        attempt: int = 1,
        immersive_delay_ms: int = 2500,
        allow_browser_recovery: "bool | Callable[[], bool]" = False,
        fresh_browser: bool = False,
        white_scene_gates: bool = True,
    ) -> dict:
        """
thin wrapper over :meth:`enter_immersive_verified`, the ONE
        DevTools-based sequence used by every immersive-entry caller in this
        codebase (flight-deck button, sandbox launch, Diagnostics, and this
        method's own callers -- ``eeg/app_runtime/protocol_bridge.py`` ->
        ``eeg/protocol_execution/conductor.py``).

        Before this method ran its own separate setup (reverse tunnel
        keep-awake, Guardian dismiss, Quest Link stop, browser force-stop)
        and then a shared tap-based confirmation core (deleted before the
        freeze, P3 cluster 3). That setup is now folded into
        ``enter_immersive_verified`` itself (steps 1-5), so this wrapper
        only adds the part specific to a FRESH relaunch that
        ``enter_immersive_verified`` does not itself own: stopping Quest
        Link streaming (a PC-VR-streaming takeover, unrelated to the
        standalone browser's own lifecycle). ``immersive_delay_ms`` is
        honored as a pre-entry settle after the (re)launch that
        ``enter_immersive_verified``'s own ``open_page`` step performs
        internally via its nonce-wait, so it is applied here as an UPPER
        bound on top of that wait rather than a separate blind sleep.

        Hardware session 5, gap (c), REVISED by correction: the separate
        ``stop_browser`` call this wrapper used to make before handing off
        is REMOVED, and stays removed -- manual passes m1/m3/m4
        (``data/hardware_session_5/manual_m{1,3,4}.log``) proved that
        force-stopping the browser (cold-starting it) makes the very next
        ``am start`` swallow the intent and show the New Tab page instead of
        navigating. By default the browser is not force-stopped before entry.
        Two opt-in exceptions exist. (1) ``fresh_browser`` (experiment path
        only, set by the protocol bridge before a Run's first stimulus) the
        previous Run's browser is force-stopped so its immersive page cannot be
        reused; the cold browser's New Tab / swallowed first intent is covered
        by the nonce-wait's bounded ``am start`` re-issue inside
        :meth:`enter_immersive_verified`. (2) ``allow_browser_recovery``
        (ledger), passed through: a force-stop and one re-entry only
        AFTER a ``page_not_loaded`` failure with an unresponsive page, never
        while a Run is recording. See
        ``enter_immersive_verified``'s own docstring (steps 5b/6) for the
        warm-browser rule and the bounded ``am start`` re-issue that
        recovers from a cold/tab-less browser instead.

        Never raises: a failure returns ``status`` != ``"ok"`` with the
        steps taken.
        """
        tag = f"[sandbox-immersive attempt {attempt}]"
        steps: list[dict] = []
        if relaunch and url:
            link = self.stop_link_streaming()
            steps.append({"step": "stop_link_streaming", "result": _strip_dict(link)})
            if link.get("status") == "ok":
                time.sleep(1.0)
            if fresh_browser:
                # Experiment Runs only: the previous Run's
                # immersive page must not be reusable. Callers set this only
                # before the Run's first stimulus (never mid-condition). The
                # cold browser's New Tab / swallowed first intent is handled
                # by the nonce-wait's bounded `am start` re-issue.
                stopped_at = datetime.now(timezone.utc).isoformat()
                stop = self.stop_browser()
                steps.append({"step": "fresh_browser_force_stop", "at": stopped_at, "result": _strip_dict(stop)})

        confirmation = self.enter_immersive_verified(
            url,
            relaunch=relaunch,
            attempt=attempt,
            nonce_wait_timeout_s=max(30.0, immersive_delay_ms / 1000.0),
            allow_browser_recovery=allow_browser_recovery,
            white_scene_gates=white_scene_gates,
        )
        logger.info(
            "%s Verified immersive entry done via enter_immersive_verified (status=%s, stage=%s)",
            tag, confirmation.get("status"), confirmation.get("stage"),
        )
        return {**confirmation, "steps": steps + list(confirmation.get("steps") or [])}

    def screenshot_png(self) -> dict:
        """
        Capture a screenshot of the headset display in PNG format.

        Returns
        -------
        dict
            The operation status and raw PNG bytes under the 'content' key.
        """
        if self.is_emulator_enabled:
            # Emulator path takes no real subprocess -- still logged (same
            # command shape as the real path) so the command log reflects
            # every capture the service took, real or synthetic, and a test
            # against the emulator can assert on it like any other command.
            self._log_adb_command(["adb", "-s", self.emulator.serial, "exec-out", "screencap", "-p"])
            return self.emulator.screenshot_png()

        try:
            device = self._authorized_device()
            if device is None:
                return {
                    "status": "error",
                    "message": "No authorized USB ADB headset found. Recheck ADB and accept USB debugging on the headset.",
                    "adb": self.adb_status(),
                }

            serial = device["serial"]
            # Retry once: exec-out can return a truncated/empty stream under adb
            # contention or a mid-transition compositor. Serialize via _ADB_LOCK so
            # a concurrent flightdeck poll can't corrupt the binary PNG stream, and
            # cap each attempt with a timeout so a hung screencap can't wedge.
            #
            # This calls subprocess.run directly (bypassing self._runner,
            # whose CommandRunner protocol returns TEXT stdout, not the raw
            # PNG bytes needed here) -- which means it is NOT covered by
            # `_LoggingCommandRunner`'s wrapper.
            # (BLOCKER) log it explicitly, once per attempt, so this is the
            # only other place besides the wrapper that needs to.
            screencap_args = ["adb", "-s", serial, "exec-out", "screencap", "-p"]
            last_detail = ""
            for attempt in range(2):
                self._log_adb_command(screencap_args)
                with _ADB_LOCK:
                    result = subprocess.run(
                        screencap_args,
                        capture_output=True,
                        check=True,
                        timeout=20,
                    )
                if result.stdout.startswith(b"\x89PNG"):
                    return {"status": "ok", "serial": serial, "content": result.stdout}
                last_detail = (
                    f"stdout_bytes={len(result.stdout)} "
                    f"first16={result.stdout[:16]!r} "
                    f"stderr={result.stderr.decode(errors='replace')[:200]!r}"
                )
                logger.warning(
                    "screencap attempt %d/2 returned non-PNG (%s) — the display may be "
                    "off (proximity uncovered) or adb was contended; retrying.",
                    attempt + 1, last_detail,
                )
                time.sleep(0.4)
            return {
                "status": "error",
                "message": "ADB screencap did not return a PNG image.",
                "details": last_detail,
            }
        except subprocess.TimeoutExpired:
            return {"status": "error", "message": "ADB screencap timed out (device unresponsive)."}
        except FileNotFoundError:
            return {"status": "error", "message": "ADB is not installed or not in PATH."}
        except subprocess.CalledProcessError as exc:
            return {
                "status": "error",
                "message": "ADB screencap failed.",
                "details": exc.stderr.decode(errors="replace"),
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def shutdown(self) -> None:
        """
        Clean up background tasks when shutting down the service.
        """
        pass
