"""Route-level tests for D-26 stage 3 (round 14 item 3) -- the settings
screen's backend: GET/POST /api/settings/config (the retired
``POST /api/settings/approve`` stub and ``eeg.study_config.approve`` were
deleted before the freeze; one test pins their absence).

Most tests monkeypatch the functions ``eeg.routes_settings`` calls at
request time (``load_config``, ``apply_edits``,
``compute_fingerprint`` -- the names it imported, not
``eeg.study_config.ACTIVE_CONFIG_PATH``, matching
``tests/test_gate4_boundary_calibration_route.py``'s own documented reason:
a ``path`` parameter default is bound at function-definition time, so
patching the constant after import would not change it). This isolates the
route's request/response wiring and error-shaping from
``eeg.study_config``'s own file-level enforcement, which
``tests/test_study_config.py`` covers directly against real tmp_path files.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import eeg.routes_settings as routes_settings
import eeg.study_config as study_config
from eeg.routes_settings import register_settings_routes
from eeg.study_config import StudyConfigError

pytestmark = pytest.mark.tier1


def _make_client() -> TestClient:
    app = FastAPI()
    register_settings_routes(app, state=None)
    return TestClient(app)


def _sample_config() -> dict:
    return {
        "schema_version": "study_config.v1",
        "operational_qc_thresholds": {
            "source": "technical_validation",
            "evidence_digest": None,
            "authored_by": None,
            "authored_on": None,
            "thresholds": {"sync_anchors_min_count": None},
            "rehearsal": {"source": "emulator", "thresholds": {"sync_anchors_min_count": 5}},
        },
        "design": {"formal_run_count": {"value": 24, "frozen": True}},
        "approvals": {
            "operational_qc_thresholds": {"approved": False, "by": None, "date": None},
        },
    }


def test_get_settings_config_returns_config_fingerprint_and_frozen_paths(monkeypatch):
    monkeypatch.setattr(routes_settings, "load_config", lambda: _sample_config())
    monkeypatch.setattr(routes_settings, "compute_fingerprint", lambda: "sha256:deadbeef")
    client = _make_client()

    response = client.get("/api/settings/config")

    assert response.status_code == 200
    body = response.json()
    assert body["fingerprint"] == "sha256:deadbeef"
    assert body["config"]["design"]["formal_run_count"]["value"] == 24
    assert "design.formal_run_count" in body["frozen_paths"]
    assert "operational_qc_thresholds" in body["approval_kinds"]


def test_get_settings_config_surfaces_a_load_failure_as_500(monkeypatch):
    def _boom():
        raise StudyConfigError("study configuration is not valid YAML")

    monkeypatch.setattr(routes_settings, "load_config", _boom)
    client = _make_client()

    response = client.get("/api/settings/config")

    assert response.status_code == 500
    assert "not valid YAML" in response.json()["error"]


def test_post_settings_config_requires_a_nonempty_edits_object():
    client = _make_client()

    response = client.post("/api/settings/config", json={})

    assert response.status_code == 400
    assert "edits" in response.json()["error"]


def test_post_settings_config_applies_edit_and_returns_saved_config(monkeypatch):
    captured = {}

    def _fake_apply_edits(edits):
        captured["edits"] = edits
        return _sample_config()

    monkeypatch.setattr(routes_settings, "apply_edits", _fake_apply_edits)
    monkeypatch.setattr(routes_settings, "compute_fingerprint", lambda: "sha256:cafef00d")
    client = _make_client()

    response = client.post(
        "/api/settings/config",
        json={"edits": {"operational_qc_thresholds.authored_by": "Testing 123"}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["saved"] is True
    assert body["fingerprint"] == "sha256:cafef00d"
    assert captured["edits"] == {"operational_qc_thresholds.authored_by": "Testing 123"}
    assert "live for the next pre-run checks" in body["message"]  # Phase 7 step (a) (old -> successor): "live for the next Arm"


def test_post_settings_config_rejects_a_frozen_field_write_with_field_and_reason(monkeypatch):
    def _refuse(edits):
        raise StudyConfigError(
            "'design.formal_run_count' is frozen and cannot be changed from this screen"
        )

    monkeypatch.setattr(routes_settings, "apply_edits", _refuse)
    client = _make_client()

    response = client.post(
        "/api/settings/config",
        json={"edits": {"design.formal_run_count": 99}},
    )

    assert response.status_code == 422
    body = response.json()
    assert body["field"] == "design.formal_run_count"
    assert "frozen" in body["error"]


def test_post_settings_approve_route_and_writer_are_deleted():
    """Pre-freeze removal (P3, cluster 1; the human researcher's ruling Q2/Q4,
    2026-11-09): the retired ``POST /api/settings/approve`` 410 stub is no
    longer registered, and ``eeg.study_config.approve`` -- its only writer,
    with no runtime caller -- is deleted. No software path writes an approval
    line from the settings module any more; approvals are signed on the
    Protocol page (``POST /api/protocol/sign``)."""

    app = FastAPI()
    register_settings_routes(app, state=None)
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/api/settings/approve" not in paths
    assert not hasattr(study_config, "approve")
    assert "approve" not in study_config.__all__

    response = TestClient(app).post(
        "/api/settings/approve",
        json={"kind": "operational_qc_thresholds", "by": "Testing 123"},
    )
    assert response.status_code in {404, 405}


def test_post_settings_config_writer_failure_is_a_plain_message_not_a_500(monkeypatch, tmp_path):
    """Polish item 4(e): a real writer refusal (symlinked config, PR #364) comes
    back as a plain-English 422, never a traceback/500."""
    import functools
    import shutil

    from eeg import study_config

    real = tmp_path / "real.yaml"
    shutil.copy(study_config.ACTIVE_CONFIG_PATH, real)
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    monkeypatch.setattr(routes_settings, "apply_edits", functools.partial(study_config.apply_edits, path=link))
    client = _make_client()

    response = client.post(
        "/api/settings/config",
        json={"edits": {"operational_qc_thresholds.thresholds.sync_anchors_min_count": 7}},
    )

    assert response.status_code == 422
    assert "symbolic link" in response.json()["error"]
    assert "nothing was written" in response.json()["error"]
