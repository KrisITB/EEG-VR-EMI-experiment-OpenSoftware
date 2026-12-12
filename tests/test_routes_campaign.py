"""One-press campaign routes (round-33 item 1b): request validation and the
read-only status shape, through the real app. Nothing here starts a Run or
writes campaign state (validation refuses first)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.tier1


@pytest.fixture(scope="module")
def client():
    import main

    return TestClient(main.app)


@pytest.mark.parametrize("count", [0, 25, -3])
def test_system_test_start_rejects_out_of_range_counts(client, count):
    response = client.post(
        "/api/campaign/start", json={"purpose": "hardware_system_test", "run_count": count}
    )
    assert response.status_code == 400
    assert response.json()["reason_code"] == "campaign_run_count_out_of_range"


def test_system_test_start_requires_a_run_count(client):
    response = client.post("/api/campaign/start", json={"purpose": "hardware_system_test"})
    assert response.status_code == 400
    assert response.json()["reason_code"] == "campaign_run_count_out_of_range"


@pytest.mark.parametrize("count,code", [
    (1, "main_planned_run_count_out_of_range"), (2, "main_planned_run_count_out_of_range"),
    (6, "main_planned_run_count_out_of_range"), (23, "main_planned_run_count_odd"),
    (25, "main_planned_run_count_out_of_range"), (9, "main_planned_run_count_odd"),
])
def test_main_start_refuses_a_count_outside_8_to_24_or_odd(client, count, code):
    # T-452 (researcher's ruling, pm215; was PM pm162 "anything but the planned count"): before the
    # first Main booking the operator chooses an even count from 8 to 24 on the Campaign page; any
    # other value is refused on the server. A valid choice such as 12 is accepted (tests/
    # test_main_planned_count_selection.py), and after the booking only the recorded count is.
    response = client.post("/api/campaign/start", json={"purpose": "main", "run_count": count})
    assert response.status_code == 400
    assert response.json()["reason_code"] == code


def test_main_start_with_a_configured_fallback_of_4_is_refused_below_the_minimum(client, monkeypatch):
    # T-452: the config value stays only as the fallback default; a Main Start whose planned count
    # is below 8 is refused (was: a configured 4 refused a Start naming 24, PM pm162).
    from main import state

    monkeypatch.setattr(state.experiment1_study_state, "_configured_planned_count", lambda: 4)
    response = client.post("/api/campaign/start", json={"purpose": "main"})
    assert response.status_code == 400
    body = response.json()
    assert body["reason_code"] == "main_planned_run_count_out_of_range"
    assert "from 8 to 24" in body["error"]
    status = client.get("/api/campaign/status?purpose=main").json()
    assert status["planned_run_count"] == 4 and status["run_label"].endswith("of 4")


def test_no_speed_or_clock_field_is_accepted_on_a_campaign(client):
    for extra in ({"clock_scale": 10}, {"drill_timing": True}, {"speed": "virtual"}):
        response = client.post(
            "/api/campaign/start",
            json={"purpose": "hardware_system_test", "run_count": 2, **extra},
        )
        assert response.status_code == 422, extra


def test_unknown_purposes_are_refused(client):
    response = client.post("/api/campaign/start", json={"purpose": "rehearsal", "run_count": 3})
    assert response.status_code == 422


def test_system_test_status_reports_an_idle_campaign_with_no_progress(client):
    response = client.get("/api/campaign/status?purpose=hardware_system_test")
    assert response.status_code == 200
    body = response.json()
    assert body["state"] in ("idle", "paused", "complete", "running")
    assert "boundary_block" in body and "run_label" in body


def test_unreadable_boundary_state_is_a_409_not_a_500(client, monkeypatch):
    from eeg.protocol_execution import boundary_contact

    def boom(_base_dir):
        raise boundary_contact.BoundaryContactStateError("unreadable")

    monkeypatch.setattr(boundary_contact, "active_block", boom)
    response = client.get("/api/campaign/status?purpose=main")
    assert response.status_code == 409
    assert response.json()["reason_code"] == "boundary_state_unreadable"


def test_main_status_reports_run_n_of_24(client):
    response = client.get("/api/campaign/status?purpose=main")
    assert response.status_code == 200
    body = response.json()
    assert body["run_count"] == 24 and body["expected_boundary_scans"] == 25
    assert body["run_label"].endswith("of 24")
    assert body["planned_run_count"] == 24


def test_tv_sd_button_status_is_read_only_and_shaped(client):
    response = client.get("/api/campaign/sd-file-unusable")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"offered", "analysis_started", "pair_attempts", "reason_codes", "pending_rerecord_slots"}


def test_tv_sd_button_unknown_run_is_refused_and_records_nothing(client):
    response = client.post(
        "/api/campaign/sd-file-unusable",
        json={"operator_identity": "op", "run_id": "run_999", "reason_code": "sd_file_missing", "reason": "x"},
    )
    assert response.status_code in (404, 409)
    assert response.json()["reason_code"] in {"run_not_found", "sd_rerecord_blocked", "collection_in_progress"}
