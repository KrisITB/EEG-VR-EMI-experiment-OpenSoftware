from __future__ import annotations

import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.acquisition.main_collection import MainCollectionController
from eeg.operational_notifications import NotificationEvent, OperationalNotificationService
from eeg.routes_diagnostics import register_diagnostic_routes
from eeg.testing.cyton_sd_production_contract import CytonSDProductionContractService


WEBHOOK = "https://hooks.slack.test/services/fake-not-a-secret"


def _wait_for(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


def test_fake_transport_receives_bounded_non_authoritative_payload_without_secret():
    sent = []
    service = OperationalNotificationService(
        environ={"EEG_SLACK_WEBHOOK_URL": WEBHOOK},
        transport=lambda url, payload, timeout: sent.append((url, payload, timeout)),
    )
    assert service.notify(NotificationEvent(
        source="diagnostic", event="complete", severity="info",
        message=f"PASS; accidental secret {WEBHOOK}",
        context={"validation_id": "qc-1", "raw_eeg_samples": [1, 2], "p_value": 0.01},
    ))
    _wait_for(lambda: len(sent) == 1)
    service.shutdown()
    _, payload, timeout = sent[0]
    encoded = str(payload)
    assert WEBHOOK not in encoded
    assert "raw_eeg_samples" not in encoded
    assert "p_value" not in encoded
    assert "Authority: notification only" in payload["text"]
    assert timeout <= 10


def test_network_failure_is_contained_and_never_raised_to_caller():
    def fail(_url, _payload, _timeout):
        raise TimeoutError("network unavailable")

    service = OperationalNotificationService(
        environ={"EEG_SLACK_WEBHOOK_URL": WEBHOOK}, transport=fail, timeout_s=0.1
    )
    assert service.notify(NotificationEvent("main_collection", "paused", "error", "gate failed"))
    _wait_for(lambda: service.status()["delivery_failures"] == 1)
    assert service.status()["last_delivery_error_class"] == "TimeoutError"
    service.shutdown()


def test_warning_deduplication_and_bounded_backpressure():
    release = threading.Event()

    def blocked(_url, _payload, _timeout):
        release.wait(0.5)

    service = OperationalNotificationService(
        environ={"EEG_SLACK_WEBHOOK_URL": WEBHOOK}, transport=blocked,
        queue_size=1, dedup_window_s=60,
    )
    warning = NotificationEvent("main_collection", "rail", "warning", "rail gate tripped")
    assert service.notify(warning)
    assert not service.notify(warning)
    _wait_for(lambda: service.status()["deduplicated"] == 1)
    accepted = [service.notify(NotificationEvent("system", f"event-{i}", "info", "bounded")) for i in range(8)]
    assert not all(accepted)
    assert service.status()["dropped"] > 0
    release.set()
    service.shutdown()


def test_unconfigured_service_exposes_status_but_never_starts_delivery():
    service = OperationalNotificationService(environ={})
    assert not service.send_test()
    assert service.status() == {
        "configured": False, "enabled": True, "minimum_severity": "info",
        "queue_depth": 0, "queue_capacity": 64, "accepted": 0, "delivered": 0,
        "dropped": 0, "deduplicated": 0, "delivery_failures": 0,
        "last_delivery_error_class": None, "authoritative": False,
    }
    service.shutdown()


def test_slack_webhook_is_off_by_default_and_never_touches_the_network(monkeypatch):
    """Offline-freeze guard: with no EEG_SLACK_WEBHOOK_URL the service opens no thread and sends nothing."""
    monkeypatch.delenv("EEG_SLACK_WEBHOOK_URL", raising=False)
    sent = []
    service = OperationalNotificationService(transport=lambda *args: sent.append(args))
    try:
        assert service.configured is False
        assert service._thread is None
        assert service.notify(NotificationEvent("t", "e", "critical", "m")) is False
        assert service.send_test() is False
        assert sent == []
    finally:
        service.shutdown()


class _CaptureNotifier:
    configured = True

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)
        return True

    def status(self):
        return {"configured": True, "enabled": True, "minimum_severity": "info", "authoritative": False}

    def send_test(self):
        return True


class _UnusedExecutor:
    pass


def test_main_notifications_follow_durable_event_and_preserve_acceptance_distinction(tmp_path):
    notifier = _CaptureNotifier()
    controller = MainCollectionController(tmp_path, _UnusedExecutor(), notifier=notifier)
    controller._state.update(
        current_formal_slot=7,
        current_run_id="run-007",
        epoch_progress={"completed": 96, "total": 96},
    )
    controller._persist()
    controller._event("phase_changed", phase="awaiting_sd")
    assert controller.events_path.exists()
    assert notifier.events[-1].event == "run_acquisition_complete"
    assert "PROVISIONAL, SD QC pending" in notifier.events[-1].message
    controller._state["accepted_count"] = 7
    controller._event("slot_accepted", slot=7, attempt_id="attempt-1")
    assert notifier.events[-1].event == "formal_slot_accepted"
    assert "formally accepted" in notifier.events[-1].message


def test_main_restart_recovery_is_persisted_before_warning(tmp_path):
    first = MainCollectionController(tmp_path, _UnusedExecutor())
    first._state.update(state="acquiring", current_formal_slot=4)
    first._persist()
    notifier = _CaptureNotifier()
    restarted = MainCollectionController(tmp_path, _UnusedExecutor(), notifier=notifier)
    assert restarted.status()["state"] == "restart_recovery_required"
    assert notifier.events[-1].event == "restart_recovery_required"
    assert "restart_recovery_required" in restarted.events_path.read_text(encoding="utf-8")


def test_cyton_terminal_notification_occurs_after_state_persistence(tmp_path):
    class PersistCheckingNotifier(_CaptureNotifier):
        def notify(self, event):
            assert (tmp_path / "current.json").exists()
            return super().notify(event)

    notifier = PersistCheckingNotifier()
    service = CytonSDProductionContractService(tmp_path, notifier=notifier)
    service._state.update(validation_id="diagnostic-1", status="RUNNING")
    service._transition("ERROR", classification="ERROR", completed_at="now")
    assert notifier.events[-1].event == "status_error"
    assert notifier.events[-1].severity == "error"


def test_status_and_explicit_test_api_never_expose_webhook():
    notifier = _CaptureNotifier()
    app = FastAPI()
    register_diagnostic_routes(app, type("State", (), {"operational_notifications": notifier})())
    client = TestClient(app)
    status = client.get("/api/operational-notifications/status")
    assert status.status_code == 200
    assert "webhook" not in status.text.lower()
    assert client.post("/api/operational-notifications/test").json() == {"accepted": True, "configured": True}
