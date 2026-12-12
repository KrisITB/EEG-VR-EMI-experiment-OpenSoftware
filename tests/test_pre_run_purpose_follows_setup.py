"""D-64: the Preparation purpose follows the device setup.

Emulators / test doubles only; no hardware. A small app with the run-page
routes and a fake state, so every source combination can be set directly."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.protocol_signing import SIGNATURE_SCOPE_MAIN
from eeg.routes_run_page import register_run_page_routes

pytestmark = [pytest.mark.tier1, pytest.mark.real_prerun_signature_gate]

MAIN_CONTENT = {"device_provenance": {
    "signature_scope": SIGNATURE_SCOPE_MAIN, "main_eligible": True, "emulator_sourced": False,
    "eeg_source": "hardware", "quest_source": "hardware"}}
# pm154: no preregistration digest is needed (or judged) for Main use.


def _device(source):
    return SimpleNamespace(state=SimpleNamespace(active_source=SimpleNamespace(value=source)))


def _make(eeg, quest, phase="development", signature=None, campaign=None):
    sig = signature
    state = SimpleNamespace(
        eeg_device=_device(eeg), vr_device=_device(quest),
        experiment1_study_state=SimpleNamespace(current=lambda: {"study_phase": phase}),
        # fix664 (EEG MINOR-1): Main readiness needs a wired live check; it agrees here.
        investigator_validation=SimpleNamespace(
            latest_protocol_signature=lambda: sig,
            protocol_currency_provider=lambda: {"status": "signed", "signature_id": (sig or {}).get("signature_id")}),
        arm_manifest_store=SimpleNamespace(current=lambda: None),
        campaign_active_purpose=lambda: campaign,
    )
    app = FastAPI()
    register_run_page_routes(app, state, None)
    return state, TestClient(app)


def _main_sig():
    return {"signature_id": "s", "snapshot_id": "abcdef0123456789ffff", "name": "T",
            "at": "2026-10-10T10:00:00+00:00", "current": True, "snapshot": {"content": MAIN_CONTENT}}


def test_both_emulator_is_rehearsal_and_fixed():
    _, c = _make("emulator", "emulator")
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] == "rehearsal" and body["allowed_purposes"] == ["rehearsal"]
    assert body["selectable"] is False
    assert c.post("/api/pre-run/purpose", json={"purpose": "rehearsal"}).status_code == 200
    for refused in ("main", "hardware_system_test"):
        r = c.post("/api/pre-run/purpose", json={"purpose": refused})
        assert r.status_code == 409 and r.json()["reason_code"] == "purpose_not_allowed_for_setup"
    assert c.get("/api/pre-run/purpose").json()["purpose"] == "rehearsal"


def test_both_hardware_before_main_is_hardware_system_test_fixed():
    _, c = _make("hardware", "hardware", phase="technical_validation")
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] == "hardware_system_test" and body["selectable"] is False
    for refused in ("main", "rehearsal"):
        assert c.post("/api/pre-run/purpose", json={"purpose": refused}).status_code == 409


def test_frozen_phase_without_main_scoped_signature_is_not_authorised():
    _, c = _make("hardware", "hardware", phase="preregistration_frozen", signature=None)
    assert c.get("/api/pre-run/purpose").json()["purpose"] == "hardware_system_test"


def test_main_signature_without_freeze_phase_is_not_authorised():
    _, c = _make("hardware", "hardware", phase="technical_validation", signature=_main_sig())
    assert c.get("/api/pre-run/purpose").json()["allowed_purposes"] == ["hardware_system_test"]


def test_main_authorised_defaults_to_main_with_hst_selectable():
    _, c = _make("hardware", "hardware", phase="preregistration_frozen", signature=_main_sig())
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] == "main" and body["selectable"] is True
    assert body["allowed_purposes"] == ["main", "hardware_system_test"]
    assert c.post("/api/pre-run/purpose", json={"purpose": "hardware_system_test"}).status_code == 200
    assert c.get("/api/pre-run/purpose").json()["purpose"] == "hardware_system_test"
    assert c.post("/api/pre-run/purpose", json={"purpose": "rehearsal"}).status_code == 409


def test_nothing_connected_yet_is_provisional_rehearsal():
    _, c = _make("none", "none")
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] == "rehearsal" and body["selectable"] is False
    assert "No device is connected yet" in body["setup_explanation"]


@pytest.mark.parametrize("eeg,quest", [("hardware", "emulator"), ("emulator", "hardware"), ("none", "hardware"), ("hardware", "none")])
def test_mixed_or_unknown_has_no_purpose_and_a_plain_explanation(eeg, quest):
    _, c = _make(eeg, quest)
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] is None and body["allowed_purposes"] == []
    assert "No purpose is set" in body["setup_explanation"]
    r = c.post("/api/pre-run/purpose", json={"purpose": "rehearsal"})
    assert r.status_code == 409 and "No purpose is set" in r.json()["error"]
    assert c.get("/api/pre-run/shared-state").json()["purpose"]["purpose"] is None
    assert c.get("/api/pre-run/readiness-signature").status_code == 409


def test_unknown_value_is_still_rejected_by_the_schema():
    _, c = _make("emulator", "emulator")
    assert c.post("/api/pre-run/purpose", json={"purpose": "bogus"}).status_code == 422


def test_running_campaign_purpose_still_wins():
    _, c = _make("emulator", "emulator", campaign="hardware_system_test")
    body = c.get("/api/pre-run/purpose").json()
    assert body["purpose"] == "hardware_system_test" and body["locked_by_campaign"] is True
    assert body["selectable"] is False
    assert c.post("/api/pre-run/purpose", json={"purpose": "rehearsal"}).status_code == 409
    assert c.post("/api/pre-run/purpose", json={"purpose": "hardware_system_test"}).status_code == 200


@pytest.mark.parametrize("eeg,quest,expected", [
    ("emulator", "emulator", "rehearsal"), ("hardware", "hardware", "hardware_system_test"),
    ("hardware", "emulator", None), ("none", "none", "rehearsal")])
def test_label_cannot_disagree_with_sources_even_after_sources_change(eeg, quest, expected):
    """A stale operator choice never survives a change of sources."""
    state, c = _make("hardware", "hardware", phase="preregistration_frozen", signature=_main_sig())
    assert c.post("/api/pre-run/purpose", json={"purpose": "hardware_system_test"}).status_code == 200
    state.eeg_device = _device(eeg)
    state.vr_device = _device(quest)
    assert c.get("/api/pre-run/purpose").json()["purpose"] == expected
    assert c.get("/api/pre-run/shared-state").json()["purpose"]["purpose"] == expected
