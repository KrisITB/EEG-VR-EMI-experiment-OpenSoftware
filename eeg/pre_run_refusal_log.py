"""Server-log line for every Pre-run step refusal.

Before this module a Pre-run step that was refused (HTTP 4xx) left nothing
in the server log: the headset response check returned 409 "no
verified immersive session: run the headset launch first" five times on the
rig and the only trace was the browser's network tab. Every refusal of a
Pre-run step action now writes one WARNING line to the app's own logger
(``eeg-vr-emi``) naming the step, the route, the HTTP status and the
server's own reason text -- plus ``failed_stage``, ``reason_code``,
``partial_record_error`` and the partial record's identity when present.

This module only *logs*. It never changes a response, a status code, what
counts as pass or fail, or any threshold: :func:`log_pre_run_refusals`
returns the wrapped endpoint's response object unchanged.

Usage, between ``@app.post(...)`` and the endpoint function::

    @app.post("/api/pre-run/headset-response-check")
    @log_pre_run_refusals("Headset response check", "POST /api/pre-run/headset-response-check")
    async def run_pre_run_headset_response_check:...
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from typing import Any, Callable, Mapping, Optional

from fastapi.responses import JSONResponse

logger = logging.getLogger("eeg-vr-emi")

_REASON_KEYS = ("error", "message", "reason", "reason_code", "detail")
_EXTRA_KEYS = ("failed_stage", "reason_code", "partial_record_error", "action")


def _reason_text(content: Mapping[str, Any]) -> str:
    for key in _REASON_KEYS:
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "(the server gave no reason text)"


def _record_summary(record: Any) -> Optional[str]:
    if not isinstance(record, Mapping):
        return None
    bits = []
    for key in ("measured_at", "complete", "blocked", "status", "check_id", "headset_serial"):
        if key in record:
            bits.append(f"{key}={record[key]!r}")
    identity = record.get("headset_identity")
    if isinstance(identity, Mapping) and identity.get("quest_serial"):
        bits.append(f"quest_serial={identity['quest_serial']!r}")
    for key in ("path", "record_path", "screenshot_path"):
        if record.get(key):
            bits.append(f"{key}={record[key]!r}")
    return "record(" + ", ".join(bits) + ")" if bits else "record(present)"


def log_pre_run_refusal(step: str, route: str, status_code: int, content: Any) -> str:
    """Write one WARNING line for a refused Pre-run step and return it."""

    body = content if isinstance(content, Mapping) else {}
    parts = [
        f"Pre-run step refused: step={step!r} route={route!r} HTTP {int(status_code)}",
        f"reason={_reason_text(body)!r}",
    ]
    for key in _EXTRA_KEYS:
        value = body.get(key)
        if value and not (key == "reason_code" and value == _reason_text(body)):
            parts.append(f"{key}={value!r}")
    summary = _record_summary(body.get("record"))
    if summary:
        parts.append(f"partial_or_blocked_{summary}")
    line = " ".join(parts)
    logger.warning(line)
    return line


def log_pre_run_problem(step: str, route: str, status_code: int, reason: str, **extra: Any) -> str:
    """WARNING line for a step that answered 200 but did not pass (an Arm
    attempt that stopped at a failed step, an immersive check that failed)."""

    parts = [
        f"Pre-run step did not pass: step={step!r} route={route!r} HTTP {int(status_code)}",
        f"reason={reason!r}",
    ]
    parts.extend(f"{key}={value!r}" for key, value in extra.items() if value not in (None, ""))
    line = " ".join(parts)
    logger.warning(line)
    return line


def _json_body(response: JSONResponse) -> Any:
    try:
        return json.loads(bytes(response.body).decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {}


def log_refusal_response(step: str, route: str, response: Any) -> Any:
    """Log ``response`` when it is a 4xx JSONResponse; return it unchanged."""

    if getattr(response, "not_a_pre_run_refusal", False):
        return response  # e.g. "Arm is already in progress": no step ran, nothing failed
    if isinstance(response, JSONResponse) and 400 <= int(response.status_code) < 500:
        log_pre_run_refusal(step, route, response.status_code, _json_body(response))
    return response


def log_pre_run_refusals(
    step: str,
    route: str,
    *,
    inspect_ok: Optional[Callable[[str, str, Any], None]] = None,
) -> Callable:
    """Decorator for an ``async`` FastAPI endpoint: logs a 4xx refusal (and,
    through ``inspect_ok``, a 200 answer that still did not pass) and returns
    the endpoint's own response unchanged.

    ``__signature__`` is set to the endpoint's *evaluated* signature so
    FastAPI resolves request bodies/parameters exactly as before, even in
    route modules that use ``from __future__ import annotations``.
    """

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            response = await fn(*args, **kwargs)
            try:
                if isinstance(response, JSONResponse):
                    log_refusal_response(step, route, response)
                elif inspect_ok is not None:
                    inspect_ok(step, route, response)
            except Exception:  # logging must never change the answer
                logger.exception("Could not log a Pre-run step outcome for %s", route)
            return response

        wrapper.__signature__ = inspect.signature(fn, eval_str=True)
        return wrapper

    return decorate


def inspect_arm_result(step: str, route: str, body: Any) -> None:
    """A 200 Arm answer whose state is not ``armed``: log the failed step(s)."""

    if not isinstance(body, Mapping) or body.get("state") == "armed":
        return
    attempts = body.get("attempts") or []
    attempt = attempts[-1] if attempts and isinstance(attempts[-1], Mapping) else {}
    steps = attempt.get("steps") or []
    failed = [s for s in steps if isinstance(s, Mapping) and not s.get("passed")]
    if not failed:
        log_pre_run_problem(step, route, 200, f"The pre-run checks did not pass (state={body.get('state')!r}).")
        return
    for s in failed:
        log_pre_run_problem(
            step, route, 200, str(s.get("message") or "(no message)"),
            arm_step=s.get("name"), attempt=attempt.get("attempt"), state=body.get("state"),
        )
