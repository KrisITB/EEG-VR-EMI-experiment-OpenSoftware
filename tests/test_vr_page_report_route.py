"""Route-level test for POST /api/quest/page_report (F1, fix-forward on
PR #242's `agent-systems-review`, round 35 item 1's headset-launch change).

The unit tests in ``tests/test_vr_enter_immersive_verified.py`` cover
``QuestService.record_page_report`` / ``get_page_report`` and the
``enter_immersive_verified`` gate directly against a Python dict, but never
through the actual HTTP route -- so they could not catch the real defect:
``QuestPageReportPayload`` (``vr/routes.py``) had no ``attempt_nonce``
field, so pydantic silently dropped the ``attempt_nonce`` key
``static/vr.html`` (``static/vr.html:299``) POSTs, and
``record_page_report`` always stored ``None`` on real hardware regardless
of what the page actually sent. This test goes through
``fastapi.testclient.TestClient`` -> the registered route -> pydantic
validation -> ``QuestService.record_page_report`` -> ``get_page_report``,
so a regression of the dropped-field shape fails here even if the
lower-level unit tests (which inject reports directly, bypassing pydantic)
still pass.

No hardware, no adb, no live server -- purely in-process, one FastAPI app
constructed for this test only.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vr.quest_control import CommandResult, QuestService
from vr.routes import register_vr_routes

pytestmark = pytest.mark.tier1


class _NoOpRunner:
    """CommandRunner-shaped duck type. Never actually invoked by this test
    -- POST /api/quest/page_report only touches
    ``state.quest.record_page_report``/``get_page_report``, which do not
    call the runner at all."""

    def run(self, args):  # pragma: no cover - not exercised by this route
        return CommandResult(stdout="", stderr="")


class _State:
    """The route only reads ``state.quest`` for this endpoint; every other
    ``register_vr_routes`` closure is registered but never invoked here."""

    def __init__(self) -> None:
        self.quest = QuestService(_NoOpRunner())


def _client() -> TestClient:
    app = FastAPI()
    register_vr_routes(app, _State(), bfm=None)
    return TestClient(app)


def test_page_report_route_accepts_attempt_nonce_and_acknowledges():
    """The exact regression shape: POST a report carrying ``attempt_nonce``
    (as ``static/vr.html`` does) via the real route and get the ack back --
    before F1, pydantic silently dropped the field, but the request still
    succeeded, which is why this was never caught until the report was read
    back (see the next test)."""
    client = _client()
    response = client.post(
        "/api/quest/page_report",
        json={
            "xr_session_state": "started",
            "refresh_rate_hz": 90.0,
            "attempt_nonce": "1789832000625-1",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_page_report_attempt_nonce_round_trips_through_get_page_report():
    """Same POST, then confirm the stored report -- read the way the gate
    reads it -- actually carries the nonce, not ``None``."""
    state = _State()
    app = FastAPI()
    register_vr_routes(app, state, bfm=None)
    client = TestClient(app)

    response = client.post(
        "/api/quest/page_report",
        json={
            "xr_session_state": "started",
            "refresh_rate_hz": 90.0,
            "attempt_nonce": "1789832000625-1",
        },
    )
    assert response.status_code == 200

    stored = state.quest.get_page_report()
    assert stored is not None
    assert stored["attempt_nonce"] == "1789832000625-1"
    assert stored["xr_session_state"] == "started"
    assert stored["refresh_rate_hz"] == 90.0


def test_page_report_without_attempt_nonce_still_stores_none():
    """The no-nonce fallback path (no relaunch) legitimately POSTs with no
    ``attempt_nonce`` at all -- confirm that shape still round-trips as
    ``None``, not an error, so the fallback path (where ``None`` is
    accepted by the gate) keeps working."""
    state = _State()
    app = FastAPI()
    register_vr_routes(app, state, bfm=None)
    client = TestClient(app)

    response = client.post(
        "/api/quest/page_report",
        json={"xr_session_state": "started", "refresh_rate_hz": 72.0},
    )
    assert response.status_code == 200

    stored = state.quest.get_page_report()
    assert stored is not None
    assert stored["attempt_nonce"] is None
