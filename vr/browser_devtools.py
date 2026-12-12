"""DevTools client for the Oculus Browser (, decisi).

Talks ONLY to the Chrome DevTools Protocol endpoint reached over USB by
``adb forward tcp:<port> localabstract:chrome_devtools_remote`` -- see
``docs/coordination/hardware_session_4/EVIDENCE.md`` for the reference
sequence this module productionises (``logs/reference_cdp_immersive.py`` in
that same session's evidence).

(operator) the trusted gesture
that starts an immersive session is delivered through this channel,
implemented as a FIXED, SMALL set of browser actions. **No free-form
JavaScript is ever accepted from any API or UI input.** Every JS expression
this module can send is a module-level constant (``_JS_XR_STATE``,
``_JS_ENTER``) or, for ``set_target_rate``, a fixed template with only a
caller-validated integer substituted -- never a string built from arbitrary
caller input. ``BrowserDevTools`` exposes exactly seven methods:
``list_tabs``, ``open_page``, ``close_stale_tabs``, ``close_tabs_by_origin``
``enter_immersive``, ``xr_state``, ``set_target_rate``.
No parameter on any of the seven accepts a JavaScript expression.

USB only: every call goes through the ``CommandRunner`` (ADB, for
``open_page``'s ``am start`` and ``close_stale_tabs``' tab bookkeeping) or a
WebSocket opened against a ``127.0.0.1:<forwarded-port>`` URL that only
exists because of that same USB ``adb forward``. Every action is optionally
logged (``log_fn``) to the same ADB/device command log every other
``QuestService`` action uses (the choke point).
"""

from __future__ import annotations

import json
import re
import shlex
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional, Protocol, Sequence
from urllib.parse import urlsplit

try:  # pragma: no cover - exercised via the real transport, not unit tests
    import websockets.exceptions as _ws_exceptions
    import websockets.sync.client as _ws_sync_client
except ImportError:  # pragma: no cover - websockets is a pinned dependency
    _ws_sync_client = None
    _ws_exceptions = None

# transport-level exceptions caught around
# list_tabs/_evaluate and wrapped as DevToolsError, so a torn-down
# forward or a refused/reset socket becomes a named stage, never
# "unexpected". `websockets`' own exceptions do NOT subclass OSError.
_TRANSPORT_ERRORS: tuple = (OSError, TimeoutError)
if _ws_exceptions is not None:  # pragma: no branch - always true when installed
    _TRANSPORT_ERRORS = _TRANSPORT_ERRORS + (_ws_exceptions.WebSocketException,)


NEEDLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# the headset ALWAYS opens the app at this exact origin -- the Oculus
# Browser's WebXR permission is per-origin including the port
# (docs/coordination/hardware_session_4/EVIDENCE.md). `open_page` refuses
# anything else outright, so a caller cannot accidentally hit an unapproved
# origin (and never gets a hung permission prompt as a result).
REQUIRED_ORIGIN = "http://127.0.0.1:8000"


class DevToolsError(RuntimeError):
    """A DevTools action did not complete as expected. Never a JS exception
    from caller-supplied code -- there is none; see module docstring."""


class WebSocketConnection(Protocol):
    """The minimal surface this module needs from a DevTools WebSocket
    connection -- matches ``websockets.sync.client.ClientConnection``
    closely enough that the real transport needs no adapter, and a fake
    transport in tests needs to implement only this."""

    def __enter__(self) -> "WebSocketConnection": ...
    def __exit__(self, *exc_info: object) -> Optional[bool]: ...
    def send(self, message: str) -> None: ...
    def recv(self, timeout: Optional[float] = None) -> str: ...


WebSocketConnector = Callable[[str], WebSocketConnection]
HttpGet = Callable[[str, float], bytes]


def _default_http_get(url: str, timeout_s: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout_s) as response:  # noqa: S310 - localhost DevTools only
        return response.read()


def _default_ws_connect(url: str) -> WebSocketConnection:
    if _ws_sync_client is None:  # pragma: no cover - dependency is pinned
        raise DevToolsError("the 'websockets' package is not installed")
    return _ws_sync_client.connect(url, open_timeout=10, close_timeout=5)


# ---------------------------------------------------------------------------
# Fixed JS expressions. Module-level constants ONLY -- see module docstring.
# ---------------------------------------------------------------------------

_JS_XR_STATE = (
    "(()=>{const s=document.querySelector('a-scene');"
    "const xr=s&&s.renderer&&s.renderer.xr?s.renderer.xr:null;"
    "const x=xr&&xr.getSession?xr.getSession():null;"
    "return JSON.stringify({vrMode:!!(s&&s.is&&s.is('vr-mode')),session:!!x,"
    "frameRate:(x&&x.frameRate)||null,error:window.__lastXrError||null})})()"
)

_JS_SCENE_READY = (
    "(()=>{const s=document.querySelector('a-scene');"
    "return JSON.stringify({ready:!!(s&&s.hasLoaded),hasScene:!!s,"
    "readyState:document.readyState})})()"
)

_JS_ENTER = (
    "(async()=>{const s=document.querySelector('a-scene');"
    "if(!s)return JSON.stringify({ok:false,error:'no a-scene'});"
    "try{await s.enterVR();window.__lastXrError=null;"
    "return JSON.stringify({ok:true,error:null})}"
    "catch(e){const msg=String(e&&e.message||e);window.__lastXrError=msg;"
    "return JSON.stringify({ok:false,error:msg})}})()"
)


def _js_set_target_rate(hz: int) -> str:
    """A fixed template with only a caller-validated integer substituted.

    ``hz`` MUST already have passed :func:`_validate_rate` before this is
    called -- this function does not itself validate, so it is never handed
    a caller-controlled string. The `%d` formatting itself only ever
    receives an ``int``, so there is no way for this to smuggle arbitrary
    JavaScript regardless of what ``hz`` was before validation.
    """
    return (
        "(()=>{try{if(typeof setTargetRate!=='function')"
        "return JSON.stringify({ok:false,error:'setTargetRate is not defined on this page'});"
        "setTargetRate(%d);return JSON.stringify({ok:true,error:null})}"
        "catch(e){return JSON.stringify({ok:false,error:String(e&&e.message||e)})}})()"
    ) % int(hz)


def _validate_needle(needle: str) -> str:
    value = str(needle or "")
    if not NEEDLE_RE.fullmatch(value):
        raise ValueError(f"needle must match [A-Za-z0-9_-]+, got {needle!r}")
    return value


def _validate_rate(hz: object, allowed_rates: Sequence[int]) -> int:
    try:
        rate = int(hz)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"target rate must be an integer, got {hz!r}") from exc
    if rate not in set(int(r) for r in allowed_rates):
        raise ValueError(f"target rate {rate} Hz is not one of the configured refresh rates {tuple(allowed_rates)}")
    return rate


@dataclass(frozen=True)
class DevToolsTab:
    id: str
    url: str
    ws_url: Optional[str]

    @classmethod
    def from_json(cls, raw: dict) -> "DevToolsTab":
        return cls(
            id=str(raw.get("id") or ""),
            url=str(raw.get("url") or ""),
            ws_url=raw.get("webSocketDebuggerUrl"),
        )


class BrowserDevTools:
    """Fixed, small action set for the Oculus Browser, reached over the
    DevTools socket ``adb forward`` exposes on ``127.0.0.1:<port>``.

    Every method appends one line to the ADB/device command log via
    ``log_fn`` (if given), the same choke point ``QuestService`` uses for
    every other action -- so a DevTools action
    is as auditable in that log as any plain ADB shell command.
    """

    def __init__(
        self,
        *,
        runner,  # vr.quest_control.CommandRunner-shaped: has .run(Sequence[str]) -> CommandResult
        serial: str,
        port: int,
        log_fn: Optional[Callable[[Sequence[str]], None]] = None,
        http_get: HttpGet = _default_http_get,
        ws_connect: WebSocketConnector = _default_ws_connect,
        http_timeout_s: float = 10.0,
        ws_timeout_s: float = 20.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # ``clock``/``sleep`` are injectable ONLY so ``wait_for_scene`` can be
        # tested without real waiting; production uses the real ones.
        self._clock = clock
        self._sleep = sleep
        self._runner = runner
        self._serial = str(serial)
        self._port = int(port)
        self._log_fn = log_fn
        self._http_get = http_get
        self._ws_connect = ws_connect
        self._http_timeout_s = http_timeout_s
        self._ws_timeout_s = ws_timeout_s

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _log(self, action: str, *detail: str) -> None:
        if self._log_fn is None:
            return
        try:
            self._log_fn(["devtools", self._serial, action, *detail])
        except Exception:  # best-effort, never breaks the action itself
            pass

    # -- discovery ---------------------------------------------------

    def list_tabs(self, *, deadline: Optional[float] = None) -> list[DevToolsTab]:
        """Return every open browser tab (``/json/list``), read-only.

        ``deadline`` is an internal, private
        knob (a ``time.monotonic`` value) used ONLY by
        ``set_target_rate``'s own bounded poll, so every HTTP call it makes
        counts against ITS caller's ack timeout rather than silently adding
        this method's own ``_http_timeout_s`` on top. Not part of the fixed
        public action set's parameters (default ``None`` preserves the
        original per-call timeout for every other caller).
        """
        http_timeout = self._http_timeout_s
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DevToolsError("DevTools /json/list: ack deadline already elapsed")
            http_timeout = min(http_timeout, remaining)
        try:
            raw = self._http_get(f"{self.base_url}/json/list", http_timeout)
        except (urllib.error.URLError, *_TRANSPORT_ERRORS) as exc:
            # a transport failure (forward torn
            # down, socket refused, timeout) is a named DevTools stage, not
            # an "unexpected" one -- the caller (`enter_immersive_verified`)
            # already catches `DevToolsError` specifically at every call site
            # that reaches this method.
            raise DevToolsError(f"DevTools /json/list request failed: {exc}") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise DevToolsError(f"DevTools /json/list did not return JSON: {exc}") from exc
        tabs = [DevToolsTab.from_json(item) for item in payload if isinstance(item, dict) and item.get("type") == "page"]
        self._log("list_tabs", f"count={len(tabs)}")
        return tabs

    def _find_tab(self, needle: str, *, deadline: Optional[float] = None) -> DevToolsTab:
        needle = _validate_needle(needle)
        for tab in self.list_tabs(deadline=deadline):
            if needle in tab.url:
                return tab
        raise DevToolsError(f"no open page tab contains {needle!r}")

    # -- browser-level (ADB) actions ----------------------------------

    def open_page(self, url: str) -> dict:
        """Open ``url`` in the Oculus Browser via ``am start`` (the trusted
        entry point -- see ``vr.quest_control.QuestService.launch_url``,
        whose intent shape this mirrors).

        Refuses any ``url`` whose origin is not exactly
        :data:`REQUIRED_ORIGIN` -- the headset always opens the app at the
        fixed 127.0.0.1:8000 origin; a different origin has never
        been granted the WebXR permission and would just hang on a prompt.

        the URL is passed through
        ``adb shell am start -d <url>`` -- the SAME command line
        ``QuestService.launch_url`` sends, and it quotes for the identical
        reason: `adb shell` re-parses the joined argv through the DEVICE's
        own ``sh``, which splits an unquoted ``&`` in the query string
        (backgrounding) and silently drops everything after it, losing the
        ``_imm_nonce``. ``shlex.quote`` here protects that device-side
        parse; it is unrelated to (and does not replace) how
        ``self._runner`` itself invokes ``adb`` on the host.
        """
        parts = urlsplit(str(url))
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin != REQUIRED_ORIGIN:
            raise ValueError(f"open_page refuses origin {origin!r}; only {REQUIRED_ORIGIN!r} is permitted (D-40)")
        args = [
            "adb", "-s", self._serial, "shell", "am", "start",
            "-a", "android.intent.action.VIEW",
            "-c", "android.intent.category.BROWSABLE",
            "-d", shlex.quote(str(url)),
            "com.oculus.browser",
        ]
        result = self._runner.run(args)
        self._log("open_page", url)
        stdout = getattr(result, "stdout", "") or ""
        ok = "Error" not in stdout
        return {"status": "ok" if ok else "error", "details": stdout}

    def close_stale_tabs(self, keep_needle: str) -> dict:
        """Close every open page tab whose URL does NOT contain
        ``keep_needle``, and every DUPLICATE tab that does (an ``am start``
        re-issue can open the same URL in a further tab). Exactly one
        matching tab -- the first ``/json/list`` returns, which is also the
        one ``enter_immersive`` picks -- is always kept."""
        keep_needle = _validate_needle(keep_needle)
        closed: list[str] = []
        kept_one = False
        for tab in self.list_tabs():
            if keep_needle in tab.url and not kept_one:
                kept_one = True
                continue
            try:
                self._http_get(f"{self.base_url}/json/close/{tab.id}", self._http_timeout_s)
                closed.append(tab.url)
            except (urllib.error.URLError, OSError):
                continue
        self._log("close_stale_tabs", keep_needle, f"closed={len(closed)}")
        return {"closed": closed}

    def close_tabs_by_origin(self, origin: str) -> dict:
        """Close every open page tab whose URL origin is exactly ``origin``.

        Origin-shaped, not needle-shaped: this is deliberately a SEPARATE
        method from :meth:`close_stale_tabs`, which is needle-shaped and
        used AFTER a known-good (nonce-carrying) tab already exists, to
        clean up everything else. ``close_tabs_by_origin`` runs BEFORE any
        such tab exists -- there is no needle yet to keep -- to clear out
        every tab left over at the app's own fixed origin from a prior
        attempt/session, so a stale tab there cannot later be mistaken for
        the fresh one this attempt is about to open (follow-up, own acceptance check).

        ``list_tabs`` is called (read-only) as the first step; if it
        raises :class:`DevToolsError` (forward torn down, socket refused,
        etc.), that propagates to the caller UNCAUGHT -- the caller is
        expected to treat "could not even enumerate tabs" as its own named
        stage. As of the review
        ``QuestService.enter_immersive_verified`` catches this itself, logs
        a ``close_tabs_by_origin_error`` step, and continues to
        ``open_page`` with NO force-stop fallback -- the browser is never
        force-stopped anywhere in that path any more; this docstring previously said the caller "falls back to
        ``stop_browser``", which stopped being true when that fallback
        was removed.
        """
        closed: list[str] = []
        for tab in self.list_tabs():
            parts = urlsplit(tab.url)
            tab_origin = f"{parts.scheme}://{parts.netloc}"
            if tab_origin != origin:
                continue
            try:
                self._http_get(f"{self.base_url}/json/close/{tab.id}", self._http_timeout_s)
                closed.append(tab.url)
            except (urllib.error.URLError, OSError):
                continue
        self._log("close_tabs_by_origin", origin, f"closed={len(closed)}")
        return {"closed": closed}

    # -- page-context actions (fixed JS only) --------------------------

    def _evaluate(
        self, tab: DevToolsTab, expression: str, *, gesture: bool, deadline: Optional[float] = None
    ) -> dict:
        if not tab.ws_url:
            raise DevToolsError(f"tab {tab.id!r} has no webSocketDebuggerUrl")
        # `deadline`, when given (only by
        # `set_target_rate`'s own bounded poll), replaces this call's own
        # `_ws_timeout_s` budget with whatever time actually remains against
        # the CALLER's overall ack deadline -- see `list_tabs` above for the
        # same pattern and why it stays out of the public parameter list.
        own_deadline = time.monotonic() + self._ws_timeout_s
        if deadline is not None:
            if deadline <= time.monotonic():
                raise DevToolsError("DevTools evaluate: ack deadline already elapsed")
            own_deadline = min(own_deadline, deadline)
        deadline = own_deadline
        try:
            with self._ws_connect(tab.ws_url) as ws:
                ws.send(json.dumps({"id": 1, "method": "Page.bringToFront", "params": {}}))
                self._recv_matching(ws, 1, deadline)
                ws.send(json.dumps({
                    "id": 2,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": expression,
                        "returnByValue": True,
                        "awaitPromise": True,
                        "userGesture": gesture,
                    },
                }))
                message = self._recv_matching(ws, 2, deadline)
        except DevToolsError:
            raise
        except _TRANSPORT_ERRORS as exc:
            # a socket-level failure (connection
            # refused/reset, a plain send/recv OSError, or one of
            # `websockets`' own exceptions -- e.g. `ConnectionClosed`,
            # `InvalidHandshake`, which do NOT subclass `OSError`, hence
            # `_TRANSPORT_ERRORS` naming both) is a named DevTools stage,
            # not "unexpected".
            raise DevToolsError(f"DevTools WebSocket transport failed: {exc}") from exc
        result = message.get("result", {})
        if "exceptionDetails" in result:
            detail = result["exceptionDetails"]
            return {"ok": False, "error": detail.get("text") or "Runtime.evaluate exception"}
        value = result.get("result", {}).get("value")
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return {"ok": False, "error": f"non-JSON evaluate result: {value!r}"}
        if isinstance(value, dict):
            return value
        return {"ok": False, "error": f"unexpected evaluate result: {value!r}"}

    @staticmethod
    def _recv_matching(ws: WebSocketConnection, message_id: int, deadline: float) -> dict:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DevToolsError(f"DevTools socket did not reply to id={message_id} in time")
            raw = ws.recv(timeout=remaining)
            try:
                message = json.loads(raw)
            except (json.JSONDecodeError, TypeError) as exc:
                raise DevToolsError(f"DevTools socket sent non-JSON message: {raw!r}") from exc
            if message.get("id") == message_id:
                return message

    def wait_for_scene(
        self, needle: str, *, timeout_s: float = 30.0, poll_interval_s: float = 0.5
    ) -> dict:
        """Bounded poll until the page carrying ``needle`` has an
        ``a-scene`` that reports ``hasLoaded``. Read-only (no gesture).

        A tab not yet carrying the needle, or a transport error, is not
        fatal: the page may still be navigating, so polling continues until
        ``timeout_s`` is spent. Returns ``{"ready": bool, "error": str|None,
        "unresponsive": bool, "waited_s": float}``; never raises
        ``DevToolsError``.

        ``unresponsive`` (ledger, session 13f) is True only when the
        LAST poll found the tab carrying ``needle`` (the page was fetched) and
        the page then gave no answer at all to ``Runtime.evaluate`` (transport
        failure or no reply in time). A page that answered "not loaded yet",
        or a tab that never appeared, is NOT unresponsive."""
        needle = _validate_needle(needle)
        start = self._clock()
        deadline = start + float(timeout_s)
        last_error: Optional[str] = None
        unresponsive = False
        ready = False
        while True:
            try:
                tab = self._find_tab(needle)
            except DevToolsError as exc:
                last_error = str(exc)
                unresponsive = False
                tab = None
            if tab is not None:
                try:
                    state = self._evaluate(tab, _JS_SCENE_READY, gesture=False)
                    unresponsive = False
                    if state.get("ready"):
                        ready = True
                        last_error = None
                        break
                    last_error = str(state.get("error") or "a-scene has not finished loading")
                except DevToolsError as exc:
                    last_error = str(exc)
                    unresponsive = True
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            self._sleep(min(float(poll_interval_s), remaining))
        waited = self._clock() - start
        self._log("wait_for_scene", needle, f"ready={ready}", f"unresponsive={unresponsive}", f"waited={waited:.1f}s")
        return {"ready": ready, "error": last_error, "unresponsive": bool(unresponsive and not ready),
                "waited_s": waited}

    def enter_immersive(self, needle: str) -> dict:
        """Bring the page carrying ``needle`` to the front and call its
        ``a-scene.enterVR()`` WITH a user gesture -- the one trusted
        activation path. Returns ``{"ok": bool, "error": str|None}``."""
        tab = self._find_tab(needle)
        result = self._evaluate(tab, _JS_ENTER, gesture=True)
        self._log("enter_immersive", needle, f"ok={result.get('ok')}")
        return result

    def xr_state(self, needle: str) -> dict:
        """Read-only: ``{"vrMode": bool, "session": bool, "frameRate":
        float|None, "error": str|None}`` for the page carrying ``needle``."""
        return self._xr_state(needle)

    def _xr_state(self, needle: str, *, deadline: Optional[float] = None) -> dict:
        tab = self._find_tab(needle, deadline=deadline)
        result = self._evaluate(tab, _JS_XR_STATE, gesture=False, deadline=deadline)
        self._log("xr_state", needle, f"session={result.get('session')}", f"frameRate={result.get('frameRate')}")
        return result

    def set_target_rate(
        self,
        needle: str,
        hz: int,
        *,
        allowed_rates: Sequence[int],
        timeout_s: float = 5.0,
        poll_interval_s: float = 0.1,
    ) -> tuple[float, float]:
        """Call the page's own ``setTargetRate(hz)`` (``static/vr.html``,
        which uses ``xrSession.updateTargetFrameRate``) and bound-poll
        ``xr_state`` until the page reports ``frameRate == hz``.

        ``hz`` must be one of ``allowed_rates`` (the configured refresh
        set) -- a rate outside it is refused before anything is sent.

        Returns ``(t_command_host_s, t_ack_host_s)``, both host wall-clock
        seconds (``time.time``) -- the lane-B calibration transition
        driver interface: ``Callable[[int], tuple[float, float]]``.

        Raises :class:`DevToolsError` if no acknowledging report arrives
        within ``timeout_s`` -- ``timeout_s`` is
        the TOTAL bound on this whole call, not just the poll loop. Every
        HTTP (`list_tabs`) and WebSocket (`_evaluate`) call this method
        makes -- the initial `setTargetRate` call included -- counts
        against the same ``overall_deadline``, so the method cannot run
        materially longer than ``timeout_s`` even if a single HTTP/WS leg
        is slow to fail.
        """
        needle = _validate_needle(needle)
        rate = _validate_rate(hz, allowed_rates)
        overall_deadline = time.monotonic() + timeout_s
        t_command = time.time()
        tab = self._find_tab(needle, deadline=overall_deadline)
        result = self._evaluate(tab, _js_set_target_rate(rate), gesture=False, deadline=overall_deadline)
        self._log("set_target_rate", needle, str(rate))
        if not result.get("ok"):
            raise DevToolsError(f"setTargetRate({rate}) failed on the page: {result.get('error')}")
        last_rate: Optional[float] = None
        while time.monotonic() < overall_deadline:
            state = self._xr_state(needle, deadline=overall_deadline)
            last_rate = state.get("frameRate")
            if last_rate is not None and round(float(last_rate)) == rate:
                t_ack = time.time()
                self._log("set_target_rate_ack", needle, str(rate), f"{t_ack - t_command:.3f}s")
                return (t_command, t_ack)
            time.sleep(min(poll_interval_s, max(0.0, overall_deadline - time.monotonic())))
        raise DevToolsError(
            f"page did not acknowledge target rate {rate} Hz within {timeout_s:g}s "
            f"(last observed frameRate={last_rate!r})"
        )


__all__ = [
    "BrowserDevTools",
    "DevToolsError",
    "DevToolsTab",
    "NEEDLE_RE",
    "WebSocketConnection",
]
