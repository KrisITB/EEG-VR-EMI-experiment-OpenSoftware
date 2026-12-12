"""Bounded browser diagnostic ingestion for the local operator dashboard."""

from __future__ import annotations

import json
import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from eeg.operational_notifications import NotificationEvent


logger = logging.getLogger("eeg-vr-emi.frontend")
MAX_DIAGNOSTIC_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 8_000
MAX_STACK_CHARS = 32_000


def _bounded_text(value: object, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else f"{text[:limit]}...[truncated]"


def register_diagnostic_routes(app, state=None) -> None:
    @app.post("/api/diagnostics/client", include_in_schema=False)
    async def ingest_client_diagnostic(request: Request):
        raw = await request.body()
        if len(raw) > MAX_DIAGNOSTIC_BYTES:
            return JSONResponse(status_code=413, content={"error": "diagnostic payload too large"})
        try:
            payload = json.loads(raw or b"{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            return JSONResponse(status_code=400, content={"error": "invalid diagnostic JSON"})
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "diagnostic payload must be an object"})

        level_name = str(payload.get("level") or "error").strip().lower()
        level = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
            "critical": logging.CRITICAL,
        }.get(level_name, logging.ERROR)
        event = _bounded_text(payload.get("event") or "client_event", 120)
        message = _bounded_text(payload.get("message"), MAX_MESSAGE_CHARS)
        stack = _bounded_text(payload.get("stack"), MAX_STACK_CHARS)
        url = _bounded_text(payload.get("url"), 2_000)
        context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
        context_json = _bounded_text(
            json.dumps(context, sort_keys=True, ensure_ascii=False, default=str),
            12_000,
        )
        logger.log(
            level,
            "client_event=%s message=%s url=%s context=%s%s",
            event,
            message,
            url,
            context_json,
            f"\n{stack}" if stack else "",
        )
        notifier = getattr(state, "operational_notifications", None)
        if notifier is not None and level >= logging.WARNING:
            try:
                notifier.notify(NotificationEvent(
                    source="frontend",
                    event=event,
                    severity="error" if level >= logging.ERROR else "warning",
                    message=message or "Browser diagnostic reported an operational fault",
                    context={"url": url},
                ))
            except Exception:
                pass
        return {"accepted": True}

    @app.get("/api/operational-notifications/status", include_in_schema=False)
    async def operational_notification_status():
        notifier = getattr(state, "operational_notifications", None)
        if notifier is None:
            return {"configured": False, "enabled": False, "minimum_severity": "info", "authoritative": False}
        return notifier.status()

    @app.post("/api/operational-notifications/test", include_in_schema=False)
    async def send_operational_notification_test():
        notifier = getattr(state, "operational_notifications", None)
        if notifier is None or not notifier.configured:
            return JSONResponse(
                status_code=409,
                content={"accepted": False, "configured": False, "error": "Slack notifications are not configured"},
            )
        return {"accepted": notifier.send_test(), "configured": True}
