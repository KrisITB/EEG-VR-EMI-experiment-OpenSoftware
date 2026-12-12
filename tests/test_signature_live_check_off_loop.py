"""fix664 (PM ruling 2; [SOFTWARE] review MINOR-1): the live signature check
builds the full signing content (~35 ms on the emulator, more on a rig with
many contact records). No door may build it on the event loop while the board
streams (board data must stay under 2 s old), so every Start door and the Re-arm
path run it on a worker thread, the pattern ``/api/pre-run/shared-state``
already uses (P7b). Re-arm builds it once, not twice.

The probe stands in for ``ProtocolSigningService.currency`` and records whether
it ran with an event loop running on its own thread (it must not). It answers
"drifted", so every door refuses before anything else happens. Emulators and
doubles only."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eeg.api_models import ProtocolStartPayload
from eeg.contracts.purpose import AcquisitionPurpose

pytestmark = [pytest.mark.tier1, pytest.mark.real_prerun_signature_gate]

PROBE_REASON = "probe: setup evidence changed since signing."


def _sig():
    return {"signature_id": "sig-1", "snapshot_id": "abcdef0123456789ffff", "name": "Tester",
            "at": "2026-10-10T10:00:00+00:00", "current": True, "invalidation_reason": None,
            "snapshot": {"content": {}}}


class Probe:
    def __init__(self, status="no_longer_current"):
        self.calls: list[bool] = []  # True = ran on a thread with a running event loop
        self.status = status

    def __call__(self):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        self.calls.append(on_loop)
        return {"status": self.status, "signature_id": "sig-1", "reason": PROBE_REASON}


@pytest.fixture()
def probed(tmp_path, monkeypatch):
    import main

    st = main.state
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    ss = getattr(st, "experiment1_study_state", None)
    if ss is not None and hasattr(ss, "data_root"):
        monkeypatch.setattr(ss, "data_root", tmp_path / "study")
    record = _sig()
    monkeypatch.setattr(st.investigator_validation, "latest_protocol_signature", lambda: record)
    probe = Probe()
    monkeypatch.setattr(st.protocol_signing, "currency", probe)
    return main.app, st, probe


@pytest.mark.parametrize("path,body", [
    ("/api/campaign/start", {"purpose": "hardware_system_test", "run_count": 2}),
    ("/api/campaign/start", {"purpose": "main"}),
    ("/api/experiments/experiment1.v1/collection-controller/start", {"mode": "full_auto", "operator_identity": "x"}),
    ("/api/experiments/experiment1.v1/collection-controller/continue", {"operator_identity": "x"}),
    ("/api/experiments/experiment1.v1/mock-run/start", {}),
])
def test_start_doors_run_the_live_check_off_the_event_loop(probed, path, body):
    app, _state, probe = probed
    with TestClient(app) as client:
        response = client.post(path, json=body)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "pre_run_signature_not_current"
    assert PROBE_REASON in response.json()["error"]
    assert probe.calls and not any(probe.calls), probe.calls


def test_campaign_start_keeps_the_stale_page_refusal_first(probed):
    """Moving the check off the loop must not reorder the refusals: a page that
    shows another campaign is still refused as stale before the signature."""
    app, _state, _probe = probed
    with TestClient(app) as client:
        response = client.post("/api/campaign/start", json={
            "purpose": "hardware_system_test", "run_count": 2, "campaign_id": "not-this-one"})
    assert response.status_code == 409
    from eeg.routes_campaign import CAMPAIGN_CHANGED_REASON
    assert response.json().get("reason_code") == CAMPAIGN_CHANGED_REASON, response.text


class _Reached(Exception):
    pass


def _use_case_state(probe):
    def _raise(_p):
        raise _Reached()
    return SimpleNamespace(
        vr_device=SimpleNamespace(state=SimpleNamespace(
            active_source=SimpleNamespace(value="emulator"), selected_mode=SimpleNamespace(value="hardware"))),
        eeg_device=SimpleNamespace(state=SimpleNamespace(selected_mode=SimpleNamespace(value="hardware"))),
        quest=SimpleNamespace(is_emulator_enabled=False),
        acquisition_purpose=SimpleNamespace(status=lambda: {"purpose": AcquisitionPurpose.TECHNICAL_VALIDATION.value}),
        arm_manifest_store=SimpleNamespace(current=lambda: None),
        experiment1_study_state=SimpleNamespace(assert_acquisition_allowed=_raise),
        investigator_validation=SimpleNamespace(latest_protocol_signature=_sig),
        protocol_signing=SimpleNamespace(currency=probe),
    )


def test_per_run_start_runs_the_live_check_off_the_event_loop():
    from eeg.protocol_start_service import start_protocol_use_case

    probe = Probe()
    payload = ProtocolStartPayload(auto_execute=True, operator_gated=True, aliasing_run_index=1)

    async def run():
        return await start_protocol_use_case(
            state=_use_case_state(probe), bfm=SimpleNamespace(is_emulator=False), ws_mgr=None,
            hypothesis_name="aliasing_nyquist_proof", payload=payload)

    refused = asyncio.run(run())
    assert refused.status_code == 409
    assert json.loads(bytes(refused.body))["reason_code"] == "pre_run_signature_not_current"
    assert probe.calls == [False]
    # signed live: the flow passes the gate (to the next stage), check still off the loop
    probe.status = "signed"
    with pytest.raises(_Reached):
        asyncio.run(run())
    assert probe.calls == [False, False]


def test_rearm_live_identity_builds_the_signing_content_once():
    import main

    probe = Probe(status="signed")
    st = main.state
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(st.investigator_validation, "latest_protocol_signature", _sig)
        mp.setattr(st.protocol_signing, "currency", probe)
        identity = st.campaign_rearm.live_identity("hardware_system_test")
    finally:
        mp.undo()
    assert identity["signature_id"] == "sig-1"
    assert probe.calls == [False]
