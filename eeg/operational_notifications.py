"""Bounded, non-authoritative operational webhook notifications.

This module deliberately has no acquisition or diagnostic control capability.
Callers persist their authoritative state first and then offer an observational
event to this best-effort queue.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping


logger = logging.getLogger("eeg-vr-emi.operational-notifications")
WEBHOOK_ENV = "EEG_SLACK_WEBHOOK_URL"
_SEVERITIES = {"info": 20, "warning": 30, "error": 40, "critical": 50}
_FORBIDDEN_CONTEXT_PARTS = (
    "raw", "sample", "spectrum", "spectra", "p_value", "pvalue", "result", "webhook", "secret"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bounded(value: object, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 14] + "...[truncated]"


def _safe_context(values: Mapping | None) -> dict[str, str | int | float | bool | None]:
    safe: dict[str, str | int | float | bool | None] = {}
    for raw_key, raw_value in list((values or {}).items())[:16]:
        key = _bounded(raw_key, 64)
        lowered = key.lower()
        if any(part in lowered for part in _FORBIDDEN_CONTEXT_PARTS):
            continue
        if isinstance(raw_value, (bool, int, float)) or raw_value is None:
            safe[key] = raw_value
        else:
            safe[key] = _bounded(raw_value)
    return safe


@dataclass(frozen=True)
class NotificationEvent:
    source: str
    event: str
    severity: str
    message: str
    context: Mapping | None = None
    recorded_at: str | None = None

    def payload(self, webhook_secret: str = "") -> dict:
        severity = self.severity.lower()
        if severity not in _SEVERITIES:
            raise ValueError(f"unsupported notification severity: {severity}")
        message = _bounded(self.message, 600)
        context = _safe_context(self.context)
        lines = [
            f"EEG-VR operational {severity.upper()}",
            f"{_bounded(self.source, 64)} / {_bounded(self.event, 96)}",
            message,
        ]
        if context:
            lines.append("Context: " + ", ".join(f"{key}={value}" for key, value in context.items()))
        lines.append(f"Recorded: {self.recorded_at or _now()}")
        lines.append("Authority: notification only; local evidence remains authoritative")
        text = "\n".join(lines)
        if webhook_secret:
            text = text.replace(webhook_secret, "<redacted>")
        return {"text": text}


def _post_webhook(url: str, payload: dict, timeout_s: float) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        if response.read(32).strip() != b"ok":
            raise RuntimeError("Slack webhook returned an unexpected response")


class OperationalNotificationService:
    """One bounded sender queue; delivery outcomes never affect callers."""

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        transport: Callable[[str, dict, float], None] = _post_webhook,
        queue_size: int = 64,
        timeout_s: float = 3.0,
        dedup_window_s: float = 300.0,
        enabled: bool | None = None,
        minimum_severity: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        values = os.environ if environ is None else environ
        self._webhook_url = str(values.get(WEBHOOK_ENV) or "").strip()
        configured_enabled = str(values.get("EEG_SLACK_NOTIFICATIONS_ENABLED", "true")).lower()
        self._enabled = (configured_enabled not in {"0", "false", "no", "off"}) if enabled is None else bool(enabled)
        requested_severity = str(minimum_severity or values.get("EEG_SLACK_MIN_SEVERITY") or "info").lower()
        self._minimum_severity = requested_severity if requested_severity in _SEVERITIES else "info"
        self._transport = transport
        self._timeout_s = max(0.1, min(float(timeout_s), 10.0))
        self._dedup_window_s = max(0.0, float(dedup_window_s))
        self._clock = clock
        self._queue: queue.Queue[dict | None] = queue.Queue(maxsize=max(1, int(queue_size)))
        self._recent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._accepted = 0
        self._delivered = 0
        self._dropped = 0
        self._deduplicated = 0
        self._delivery_failures = 0
        self._last_delivery_error_class: str | None = None
        if self.configured and self._enabled:
            self._thread = threading.Thread(
                target=self._run,
                name="eeg-slack-operational-notifier",
                daemon=True,
            )
            self._thread.start()

    @property
    def configured(self) -> bool:
        return bool(self._webhook_url)

    def status(self) -> dict:
        with self._lock:
            return {
                "configured": self.configured,
                "enabled": self._enabled,
                "minimum_severity": self._minimum_severity,
                "queue_depth": self._queue.qsize(),
                "queue_capacity": self._queue.maxsize,
                "accepted": self._accepted,
                "delivered": self._delivered,
                "dropped": self._dropped,
                "deduplicated": self._deduplicated,
                "delivery_failures": self._delivery_failures,
                "last_delivery_error_class": self._last_delivery_error_class,
                "authoritative": False,
            }

    def notify(self, event: NotificationEvent) -> bool:
        severity = event.severity.lower()
        if severity not in _SEVERITIES:
            return False
        if not self.configured or not self._enabled or _SEVERITIES[severity] < _SEVERITIES[self._minimum_severity]:
            return False
        payload = event.payload(self._webhook_url)
        if severity in {"warning", "error", "critical"}:
            fingerprint_material = json.dumps(
                {
                    "source": _bounded(event.source, 64),
                    "event": _bounded(event.event, 96),
                    "severity": severity,
                    "message": _bounded(event.message, 600),
                    "context": _safe_context(event.context),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            fingerprint = hashlib.sha256(fingerprint_material.encode("utf-8")).hexdigest()
            now = self._clock()
            with self._lock:
                previous = self._recent.get(fingerprint)
                if previous is not None and now - previous < self._dedup_window_s:
                    self._deduplicated += 1
                    return False
                self._recent[fingerprint] = now
                self._recent = {
                    key: seen for key, seen in self._recent.items()
                    if now - seen < self._dedup_window_s
                }
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            with self._lock:
                self._dropped += 1
            return False
        with self._lock:
            self._accepted += 1
        return True

    def send_test(self) -> bool:
        return self.notify(NotificationEvent(
            source="system",
            event="operator_test",
            severity="info",
            message="Slack operational notifications are configured. No experiment state was changed.",
            context={"action": "explicit_test"},
        ))

    def _run(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                payload = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if payload is None:
                self._queue.task_done()
                continue
            try:
                self._transport(self._webhook_url, payload, self._timeout_s)
            except Exception as exc:  # delivery is deliberately fail-open for callers
                with self._lock:
                    self._delivery_failures += 1
                    self._last_delivery_error_class = type(exc).__name__
                logger.warning("Operational notification delivery failed (%s)", type(exc).__name__)
            else:
                with self._lock:
                    self._delivered += 1
            finally:
                self._queue.task_done()

    def shutdown(self, timeout_s: float = 4.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, min(float(timeout_s), self._timeout_s + 1.0)))


__all__ = ["NotificationEvent", "OperationalNotificationService", "WEBHOOK_ENV"]
