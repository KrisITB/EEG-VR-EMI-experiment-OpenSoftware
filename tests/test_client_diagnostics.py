from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.routes_diagnostics import register_diagnostic_routes


def test_client_diagnostic_is_bounded_and_logged(caplog):
    app = FastAPI()
    register_diagnostic_routes(app)

    with caplog.at_level(logging.ERROR, logger="eeg-vr-emi.frontend"):
        response = TestClient(app).post(
            "/api/diagnostics/client",
            json={
                "event": "eeg_websocket_message_error",
                "level": "error",
                "message": "SmoothieChart is not defined",
                "stack": "stack line",
                "url": "http://localhost:8000/",
                "context": {"payload_type": "eeg_chunk"},
            },
        )

    assert response.status_code == 200
    assert response.json() == {"accepted": True}
    assert "client_event=eeg_websocket_message_error" in caplog.text
    assert "SmoothieChart is not defined" in caplog.text
    assert "stack line" in caplog.text


def test_client_diagnostic_rejects_oversized_payload():
    app = FastAPI()
    register_diagnostic_routes(app)
    response = TestClient(app).post(
        "/api/diagnostics/client",
        content=b"x" * (64 * 1024 + 1),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
