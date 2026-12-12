"""Production recovery for the automatic campaign retry (``eeg.campaign_auto_retry``).

It does what an operator does after such a pause, in the same order, through the SAME
code an operator press reaches -- never a shortcut around a gate:

0. for the long-pause Arm refusal ("Cyton pre-command mode query did not prove default
   mode") the Arm Restart (``POST /api/arm/restart``, ``ack_warning``), then step 1
   -- what cleared it by hand;
1. board configuration recovery (``bfm.recover_normal_configuration``, the logic behind
   ``POST /api/board/configuration/recover``) for an SD-acknowledgement, radio-lock
"Board configuration not yet confirmed" / "EEG stream not running"
   non-evaluable pre-flight impedance (no channel named) or
   long-pause Arm refusal cause; if it fails, step 2. If it succeeds on a real board
   but leaves the physical stream stopped (it restarts the stream only when it was
   running before; a failed SD close leaves it stopped -- Run 4), the
   stream is restarted by the operator's own EEG Off -> Real toggle (step
   ``restart_eeg_stream``, the step 2 code path) before anything else; a failed
   restart ends the recovery;
2. EEG reconnect: EEG mode Off, then back to Real (Emulator on an emulator) -- what the
   operator's toggle does (a bare "real" request is a no-op when already real, except that
   since a Connect on a stream-lost hardware session opens a fresh session)
   always for an EEG stream loss;
3. headset wake and prepare over ADB (``change_headset_connection(state, "connect")``,
   the Pre-run step 2 Connect;) when the headset gate is in scope
4. after a reconnect, the between-sittings contact check (``POST /api/impedance?
   phase=sitting``) -- INFORMATION ONLY since was amended (human
   researcher: "it should be only information not blocking anything. pre-run
   test will validate contacts") it is measured and recorded (step ``sitting_check``
   ``blocking: False``, with ``car.SITTING_CHECK_INFORMATION_ONLY_TEXT``), a refused check
   is recorded the same way, and the Arm below runs either way;
5. a full Arm (``POST /api/arm``, the campaign's own purpose: ``hardware_system_test`` or
   ``main``), which -- exactly as for an operator press -- re-runs every Arm check
   and continues the same campaign.

Main (the live ``MainCollectionController`` path) differs in one fail-closed way:
step 0 never calls ``/api/arm/restart`` (it would reset the pair-state machine: the
immediate pair retry and the pre-check count) -- it only refills the 3-press Arm budget,
and keeps the pair state, the frozen manifest and the slot. (operator) Main
may continue across a reconnect, so steps 2 and 4 run for Main exactly as for technical
validation (the sitting check binds to the paused Main collection's id; information only,
step 4); a failed Arm contact step that names channels still stops the retries (a Run's own
contact check is not retried either), and a code change still refuses the Main
re-arm (``rearm_resume_refused``: needs a person). For technical
validation, step 0 is skipped (needs a person) whenever the Restart would reset pair-state
counters the normal re-arm keeps (a pair paused from Pre-check / immediate pair retry).

Steps 0, 4 and 5 go through the app's own routes in-process (a direct ASGI call), so
the refusal logging, the one-Arm-at-a-time lock and every gate apply unchanged. Nothing
here sets or reads a threshold.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Optional

from eeg import campaign_auto_retry as car
from eeg.headset_session import change_headset_connection, headset_gate_in_scope

#: The purpose assumed when the campaign status names none (the technical-validation path).
PURPOSE = "hardware_system_test"
OPERATOR_STOPPED = "cancelled by the operator"
OPERATOR_ACTIVE = "operator_activity"
#: Upper bound on the wait for a sitting contact check to finish (it is a 16-channel scan).
SITTING_CHECK_TIMEOUT_S = 900.0
SITTING_CHECK_POLL_S = 1.0

Request = Callable[..., Awaitable[tuple[int, dict]]]


def asgi_request(app) -> Request:
    """``await request("POST", path, params=..., json=...) -> (status, body)`` against ``app`` in-process.

    A minimal ASGI HTTP call (no network, no extra dependency: the pinned runtime has no
    HTTP client), so the request passes the app's own middleware, route and gates."""

    import json as _json
    from urllib.parse import urlencode

    async def request(method: str, path: str, *, params: Optional[dict] = None, json: Any = None):
        payload = b"" if json is None else _json.dumps(json).encode("utf-8")
        headers = [(b"host", b"campaign-auto-retry.local")]
        if json is not None:
            headers += [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method.upper(), "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": urlencode(params or {}).encode(), "root_path": "", "headers": headers,
            "client": ("127.0.0.1", 0), "server": ("campaign-auto-retry.local", 80),
        }
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.Event().wait()  # never: the request body is complete

        status = 500
        chunks: list[bytes] = []

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await app(scope, receive, send)
        raw = b"".join(chunks)
        try:
            body = _json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {"error": raw.decode("utf-8", "replace")}
        return status, body if isinstance(body, dict) else {"body": body}

    return request


#: Contact-step outcomes with no verdict on the electrodes: only these may be retried.
_NO_VERDICT_CONTACT_STATUSES = frozenset({"no_record", "board_unavailable"})
_CONTACT_STEPS = ("impedance", "eeg_preflight")


def _contact_facts(value: Any, statuses: set, failures: list) -> None:
    """Collect every ``contact_status`` and every non-empty ``failures``/``failed_channels``."""

    if isinstance(value, dict):
        status = value.get("contact_status")
        if isinstance(status, str):
            statuses.add(status)
        for key in ("failures", "failed_channels"):
            if value.get(key):
                failures.append(value[key])
        for item in value.values():
            _contact_facts(item, statuses, failures)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _contact_facts(item, statuses, failures)


def is_contact_verdict_failure(step: dict) -> bool:
    """Fail closed: a failed Arm contact step stops the retries unless it plainly
    reached NO verdict on the electrodes (no record yet, board unavailable).

    Re-scanning until a scan passes would be QC shopping, so any verdict -- channels
    named or not (e.g. "The contact record fails the frozen phantom contact policy")
    -- needs a person.
    """

    name = step.get("name")
    if name not in _CONTACT_STEPS:
        return False
    if step.get("passed") is True:
        # amended: a PASSING step (e.g. Arm step 3 passing a sitting check
        # as information only, its strict verdict kept in the detail) is never a failure.
        return False
    message = str(step.get("message") or "")
    if car.is_contact_qc_failure(message) or "contact policy" in message.lower():
        return True
    statuses: set = set()
    failures: list = []
    _contact_facts(step.get("detail"), statuses, failures)
    if failures or (statuses - _NO_VERDICT_CONTACT_STATUSES - {"qualified"}):
        return True
    if name == "impedance":
        # The contact step itself: only an explicit no-verdict status may retry.
        return not (statuses and statuses <= _NO_VERDICT_CONTACT_STATUSES)
    return False


#: The lock-busy texts before run-check redesign B phase 7 step (a), kept so a
#: body without the reason code (an older server) is still recognised.
_LEGACY_ARM_LOCK_BUSY_PREFIX = "Arm is"


def _arm_lock_busy(status: int, body: dict) -> bool:
    """the Arm route's one-at-a-time lock refused (an operator Arm/Restart is running).

    Keyed on the stable reason code (``pre_run_checks_in_progress``); the old
    text form ("Arm is... in progress") is still recognised during the transition."""

    if status != 409:
        return False
    body = body or {}
    if body.get("reason_code") == "pre_run_checks_in_progress":
        return True
    text = str(body.get("error") or "")
    return text.startswith(_LEGACY_ARM_LOCK_BUSY_PREFIX) and "in progress" in text


def _failed_arm_steps(body: dict) -> list[dict]:
    failed: list[dict] = []
    for attempt in body.get("attempts") or []:
        for step in (attempt or {}).get("steps") or []:
            if isinstance(step, dict) and not step.get("passed"):
                failed.append(step)
    return failed


class LiveRecoveryActions:
    def __init__(
        self,
        state,
        bfm,
        request: Request,
        *,
        sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
        sitting_timeout_s: float = SITTING_CHECK_TIMEOUT_S,
        sitting_poll_s: float = SITTING_CHECK_POLL_S,
        headset_connect: Optional[Callable[[Any], Awaitable[dict]]] = None,
    ) -> None:
        self.state = state
        self.bfm = bfm
        self.request = request
        self.sleep = sleep or asyncio.sleep
        self.sitting_timeout_s = float(sitting_timeout_s)
        self.sitting_poll_s = float(sitting_poll_s)
        self._headset_connect = headset_connect or (lambda st: change_headset_connection(st, "connect"))
        self._eeg_revision: Optional[int] = None

    # ------------------------------------------------------- operator activity
    def _current_eeg_revision(self) -> Optional[int]:
        try:
            return int(self.state.eeg_device.state.selection_revision)
        except Exception:  # noqa: BLE001 -- no revision to compare: that check is skipped
            return None

    def _operator_activity(self, *, own_contact_check: bool = False) -> Optional[str]:
        """What a person is doing on the rig right now, or None.

        A contact check (not the retry's own), an Arm in progress (the Arm route's
        one-at-a-time lock, exposed as ``state.arm_in_progress``), or an EEG mode change
        since the retry last touched it: the retry withdraws, it never works underneath."""

        if not own_contact_check and getattr(self.bfm, "_impedance_running", False):
            return "a contact check is running"
        arm_busy = getattr(self.state, "arm_in_progress", None)
        try:
            if callable(arm_busy) and arm_busy():
                return "the pre-run checks are in progress"
        except Exception:  # noqa: BLE001 -- unreadable: fail closed
            return "the pre-run checks state could not be read"
        if self._eeg_revision is not None and self._current_eeg_revision() != self._eeg_revision:
            return "the EEG mode was changed"
        return None

    # ----------------------------------------------------------------- steps
    async def _recover_board(self, steps: list) -> bool:
        try:
            result = await self.bfm.recover_normal_configuration()
        except Exception as exc:  # noqa: BLE001 -- a refused recovery falls through to a reconnect
            steps.append({"step": "recover_board", "status": "failed", "detail": f"{type(exc).__name__}: {exc}"})
            return False
        ok = isinstance(result, dict) and result.get("status") == "recovered"
        steps.append({"step": "recover_board", "status": "ok" if ok else "failed",
                      "detail": None if ok else str((result or {}).get("status"))})
        return ok

    def _recovered_but_not_streaming(self) -> bool:
        """A real board whose configuration is known and not under recovery, but whose
        physical stream is stopped -- exactly the state the Arm liveness check refuses
        as "EEG stream not running". Unreadable status: False (nothing is toggled)."""

        status_of = getattr(self.bfm, "configuration_status", None)
        if not callable(status_of):
            return False
        try:
            board = status_of() or {}
        except Exception:  # noqa: BLE001 -- unreadable: leave it to the Arm's own check
            return False
        return (
            board.get("source") == "hardware"
            and not board.get("recovery_required")
            and bool((board.get("configuration") or {}).get("known"))
            and not board.get("physical_streaming")
        )

    async def _reconnect_eeg(self, steps: list, *, step: str = "reconnect_eeg") -> bool:
        target = "emulator" if getattr(self.bfm, "is_emulator", False) else "real"
        # plan A1 (pm341, one reconnect owner): the shared reconnect, never at the same
        # time as the stream-loss reconnect (both take state.eeg_reconnect_lock).
        from eeg.app_runtime.state import reconnect_eeg_off_then

        try:
            await reconnect_eeg_off_then(self.state, target, selected_by="campaign_auto_retry")
        except Exception as exc:  # noqa: BLE001
            steps.append({"step": step, "status": "failed", "detail": f"{type(exc).__name__}: {exc}"})
            return False
        finally:
            self._eeg_revision = self._current_eeg_revision()  # our own change is not the operator's
        streaming = bool(getattr(self.bfm, "is_streaming", False))
        lost = bool(getattr(self.bfm, "stream_loss_detected", False))
        stopped = self._recovered_but_not_streaming()
        ok = streaming and not lost and not stopped
        steps.append({"step": step, "status": "ok" if ok else "failed",
                      "detail": None if ok else ("stream lost" if lost else "board not streaming")})
        return ok

    async def _restart_arm(self, steps: list) -> Optional[bool]:
        """the Arm panel's Restart, through the app's own route (its lock and
        every effect unchanged), as the operator pressed it to clear the refusal. None = refused by the Arm lock
        (an operator Arm or Restart is in progress)."""

        status, body = await self.request("POST", "/api/arm/restart", json={"ack_warning": True})
        if _arm_lock_busy(status, body):
            steps.append({"step": "restart_arm", "status": "operator_active", "detail": str(body.get("error"))})
            return None
        ok = status == 200
        steps.append({"step": "restart_arm", "status": "ok" if ok else "refused",
                      "detail": None if ok else str(body.get("error") or f"HTTP {status}")})
        return ok

    def _pair_restart_hazard(self) -> Optional[str]:
        """why an Arm Restart would weaken the pair-repeat rule, else None.

        The Restart resets the pair-state machine (``restart``: ``pair_retry_used`` and
        ``precheck_attempts`` back to zero), while the normal re-arm Continue keeps them
        for a pause from Pre-check / immediate pair retry (from anywhere else Continue
        resets them too). Fail closed: an unreadable pair state is a hazard."""

        protocols = getattr(self.state, "protocols", None)
        if protocols is None:
            return None  # no pair-state machine in this app: nothing to reset
        try:
            machine = protocols.pair_state_machine
            value = str(getattr(machine.state, "value", machine.state))
            if value not in ("stopped", "paused"):
                return None  # the Restart's pair-state reset is refused from here: nothing changes
            paused_from = getattr(machine, "_paused_from", None)
            paused_from = str(getattr(paused_from, "value", paused_from) or "")
            if paused_from in ("pre_check", "immediate_pair_retry"):
                # Continue resumes exactly there, keeping the used pre-checks and the pair retries so far; the Restart would hand out fresh ones.
                return (f"the pair is paused from {paused_from.replace('_', ' ')} "
                        f"({int(machine.precheck_attempts or 0)} pre-check attempt(s) used, "
                        f"pair retried so far: {int(getattr(machine, 'pair_retry_count', 0) or 0)})")
            # Any other Stopped/Paused state: Continue itself restarts the pair at a fresh
            # Pre-check with fresh counters (pair_state_machine.continue_), so the
            # Restart's reset of them gives nothing extra.
        except Exception as exc:  # noqa: BLE001 -- fail closed
            return f"the pair state could not be read ({type(exc).__name__})"
        return None

    def _reset_arm_budget(self, steps: list) -> bool:
        """Main's safe equivalent of the Arm Restart for the long-pause Arm refusal: refill
        the 3-press Arm budget only (what the Restart did to clear the refusal), without
        touching the pair state, the frozen manifest, the acquisition purpose or the
        headset. Called only after ``blocked()`` found no Arm in progress; it is synchronous,
        so no Arm press can start in between on the event loop."""

        budget = getattr(self.state, "arm_attempt_budget", None)
        if budget is None:
            steps.append({"step": "reset_arm_budget", "status": "not_needed"})
            return True
        used = getattr(budget, "attempts_used", None)
        budget.reset()
        steps.append({"step": "reset_arm_budget", "status": "ok", "detail": f"attempts used before: {used}"})
        return True

    async def _prepare_headset(self, steps: list, purpose: str = PURPOSE) -> bool:
        if not headset_gate_in_scope(self.state, purpose):
            steps.append({"step": "prepare_headset", "status": "not_needed"})
            return True
        try:
            body = await self._headset_connect(self.state)
        except Exception as exc:  # noqa: BLE001
            steps.append({"step": "prepare_headset", "status": "failed", "detail": f"{type(exc).__name__}: {exc}"})
            return False
        ok = bool((body or {}).get("prepared"))
        steps.append({"step": "prepare_headset", "status": "ok" if ok else "failed",
                      "detail": None if ok else str((body or {}).get("message"))})
        return ok

    async def _sitting_check(self, steps: list, should_continue: Callable[[], bool]) -> Optional[str]:
        """Run the between-sittings check to completion, as INFORMATION ONLY (amended
        operator: "it should be only information not blocking anything").

        None when the re-arm may go on -- the check finished, or the route refused it (both
        recorded ``blocking: False``; its contact result never stops anything). Otherwise
        the reason the board is not free for the Arm: ``OPERATOR_STOPPED`` (the operator
        stopped the retry during the scan), ``OPERATOR_ACTIVE``, or a scan that did not
        finish (it still owns the board)."""

        info = {"blocking": False, "note": car.SITTING_CHECK_INFORMATION_ONLY_TEXT}
        status, body = await self.request("POST", "/api/impedance", params={"phase": "sitting"})
        if status != 200:
            reason = str(body.get("error") or body.get("message") or f"HTTP {status}")
            steps.append({"step": "sitting_check", "status": "refused", "detail": reason, **info})
            return None
        waited = 0.0
        while getattr(self.bfm, "_impedance_running", False):
            if not should_continue():
                steps.append({"step": "sitting_check", "status": "cancelled", "detail": f"{waited:.0f} s"})
                return OPERATOR_STOPPED
            activity = self._operator_activity(own_contact_check=True)
            if activity is not None:
                steps.append({"step": "sitting_check", "status": "operator_active", "detail": activity})
                return OPERATOR_ACTIVE
            if waited >= self.sitting_timeout_s:
                steps.append({"step": "sitting_check", "status": "timed_out", "detail": f"{waited:.0f} s"})
                return "the contact check did not finish"
            await self.sleep(self.sitting_poll_s)
            waited += self.sitting_poll_s
        steps.append({"step": "sitting_check", "status": "done", **info})
        return None

    async def _rearm(self, steps: list, purpose: str = PURPOSE) -> dict:
        status, body = await self.request("POST", "/api/arm", json={"purpose": purpose})
        if _arm_lock_busy(status, body):
            steps.append({"step": "rearm", "status": "operator_active", "detail": str(body.get("error"))})
            return {"resumed": False, "operator_active": True, "reason": str(body.get("error")), "steps": steps}
        resume = body.get("campaign_resume") if isinstance(body, dict) else None
        if status == 200 and isinstance(resume, dict) and resume.get("resumed"):
            steps.append({"step": "rearm", "status": "armed_and_resumed"})
            return {"resumed": True, "steps": steps}
        if status == 200 and isinstance(resume, dict):
            reason = str(resume.get("reason") or resume.get("reason_code") or "the campaign did not continue")
            steps.append({"step": "rearm", "status": "armed_not_resumed", "detail": reason})
            return {"resumed": False, "needs_human": True, "reason": reason, "steps": steps}
        failed = _failed_arm_steps(body) if status == 200 else []
        if failed:
            messages = "; ".join(f"{s.get('name')}: {s.get('message')}" for s in failed)
            contact = any(is_contact_verdict_failure(s) for s in failed)
            steps.append({"step": "rearm", "status": "contact_failed" if contact else "arm_failed",
                          "detail": messages})
            return {"resumed": False, "contact_qc_failure": contact, "reason": messages, "steps": steps}
        reason = str(body.get("error") or body.get("reason") or f"HTTP {status}")
        code = str(body.get("reason_code") or "")
        steps.append({"step": "rearm", "status": "refused", "detail": reason})
        # Waiting cannot fix these: an exhausted Arm budget, or a re-arm the campaign refuses
        # (changed protocol/software/hardware, an active contact block).
        needs_human = code == "rearm_resume_refused" or "Readiness checks have failed on all" in reason
        return {"resumed": False, "needs_human": needs_human,
                "contact_qc_failure": car.is_contact_qc_failure(reason), "reason": reason, "steps": steps}

    # -------------------------------------------------------------- recover
    async def recover(self, *, cause: str, campaign: dict, should_continue: Callable[[], bool]) -> dict:
        steps: list[dict] = []
        purpose = str((campaign or {}).get("purpose") or PURPOSE)
        if purpose not in car.RETRY_PURPOSES:
            # Fail closed: nothing is touched for a purpose the retry does not cover.
            steps.append({"step": "purpose", "status": "not_retried", "detail": purpose})
            return {"resumed": False, "needs_human": True,
                    "reason": f"a {purpose!r} campaign is not retried", "steps": steps}
        self._eeg_revision = self._current_eeg_revision()

        def stopped() -> dict:
            why = getattr(should_continue, "stop_reason", None)
            if callable(why) and why() == "time_limit":
                # the Run's 30-minute deadline stopped it, not a person.
                steps.append({"step": "cancelled", "status": "time_limit"})
                return {"resumed": False, "reason": car.TIME_LIMIT_STOPPED_TEXT,
                        "steps": steps}
            steps.append({"step": "cancelled", "status": "operator"})
            return {"resumed": False, "reason": OPERATOR_STOPPED, "steps": steps}

        def failed(reason: str) -> dict:
            return {"resumed": False, "reason": reason, "steps": steps}

        def blocked() -> Optional[dict]:
            """None while the retry may go on; else the result that ends it here."""
            if not should_continue():
                return stopped()
            activity = self._operator_activity()
            if activity is not None:
                steps.append({"step": "operator_active", "status": "withdrawn", "detail": activity})
                return {"resumed": False, "operator_active": True, "reason": activity, "steps": steps}
            return None

        if (stop := blocked()) is not None:
            return stop
        main = purpose == "main"

        reconnected = False
        if cause in car.ARM_RESTART_CAUSES:
            if main:
                self._reset_arm_budget(steps)
            else:
                hazard = self._pair_restart_hazard()
                if hazard is not None:
                    steps.append({"step": "restart_arm", "status": "not_retried", "detail": hazard})
                    return {"resumed": False, "needs_human": True, "steps": steps, "reason": (
                        f"restarting the pre-run checks would reset the pair state ({hazard}), which would weaken "
                        "the pair-repeat rule")}
                restarted = await self._restart_arm(steps)
                if restarted is None:
                    return {"resumed": False, "operator_active": True, "reason": "the pre-run checks are in progress",
                            "steps": steps}
                if not restarted:
                    return failed("the pre-run checks could not be restarted")
            if (stop := blocked()) is not None:
                return stop
        if cause in car.BOARD_RECOVERY_CAUSES or cause in car.ARM_RESTART_CAUSES:
            if not await self._recover_board(steps):
                if (stop := blocked()) is not None:
                    return stop  # never a reconnect underneath an operator's scan or Arm
                if not await self._reconnect_eeg(steps):
                    return failed("the EEG board could not be recovered or reconnected")
                reconnected = True
            elif self._recovered_but_not_streaming():
                # (Run 4) recovered, but the stream is stopped, so
                # the Arm would refuse it. Restart it the operator's way first.
                if (stop := blocked()) is not None:
                    return stop
                if not await self._reconnect_eeg(steps, step="restart_eeg_stream"):
                    return failed("the EEG stream could not be restarted after the board recovery")
                reconnected = True
        elif cause == car.STREAM_LOSS:
            if not await self._reconnect_eeg(steps):
                return failed("the EEG board could not be reconnected")
            reconnected = True
        if (stop := blocked()) is not None:
            return stop
        if not await self._prepare_headset(steps, purpose):
            return failed("the headset could not be woken and prepared")
        if (stop := blocked()) is not None:
            return stop
        if reconnected:
            problem = await self._sitting_check(steps, should_continue)
            if problem == OPERATOR_STOPPED:
                return stopped()
            if problem == OPERATOR_ACTIVE:
                return {"resumed": False, "operator_active": True, "reason": problem, "steps": steps}
            if problem is not None:
                # Only a scan that did not finish (it still owns the board); never a contact verdict.
                return failed(problem)
            if (stop := blocked()) is not None:
                return stop
        return await self._rearm(steps, purpose)


__all__ = ["LiveRecoveryActions", "asgi_request", "is_contact_verdict_failure"]
