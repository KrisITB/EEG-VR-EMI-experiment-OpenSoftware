"""P10 (inventory cluster 6, Q5 = A; Q1 CONVERT).

Q5 = A (the human researcher's decision, "A, refuse"): a PLAIN Start under a
REHEARSAL Arm is refused; a rehearsal Run is started with the Mock Run. The
Experiment page already sends the Mock Run (EEG emulator) or the dedicated Main
start (real EEG) and never a plain aliasing Start, so the refusal closes the
direct-API door only.

Q1 CONVERT: every Experiment 1 start is refresh-managed. The non-formal refresh
verification is switched on for every aliasing start (Main and technical
validation then switch it off and run the Main refresh procedure instead); the
``PHASE6B_NONFORMAL_PROTOCOL_ENABLED`` environment switch is gone.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

import eeg.app_runtime.protocol_bridge as protocol_bridge
import eeg.protocol_start_service as protocol_start_service
from eeg.api_models import ProtocolStartPayload
from eeg.protocol_start_service import (
    DEDICATED_MOCK_START,
    refresh_procedure_config,
    start_protocol_use_case,
)

pytestmark = pytest.mark.tier1


class _Mode:
    def __init__(self, value: str):
        self.value = value


def _state(armed_purpose):
    selected = []
    manifest = (
        SimpleNamespace(configuration={"purpose": armed_purpose}, config_fingerprint="fp")
        if armed_purpose is not None
        else None
    )
    return SimpleNamespace(
        vr_device=SimpleNamespace(
            state=SimpleNamespace(active_source=_Mode("emulator"), selected_mode=_Mode("emulator"))
        ),
        arm_manifest_store=SimpleNamespace(current=lambda: manifest),
        # Anything past the refusal would select a purpose: record it.
        acquisition_purpose=SimpleNamespace(
            status=lambda: {"purpose": None},
            select=lambda purpose: selected.append(purpose),
        ),
        selected=selected,
    )


async def _plain_start(state):
    return await start_protocol_use_case(
        state=state,
        bfm=SimpleNamespace(is_emulator=True),
        ws_mgr=SimpleNamespace(),
        hypothesis_name="aliasing_nyquist_proof",
        payload=ProtocolStartPayload(operator_gated=True, auto_execute=True, aliasing_run_index=1),
    )


@pytest.mark.asyncio
async def test_plain_start_under_a_rehearsal_arm_is_refused_before_anything_changes():
    state = _state("rehearsal")

    result = await _plain_start(state)

    assert result.status_code == 409
    body = result.body.decode("utf-8")
    assert "rehearsal_plain_start_refused" in body
    assert "Mock Run" in body
    assert "Nothing was started" in body
    assert state.selected == []


@pytest.mark.asyncio
async def test_mock_run_door_under_a_rehearsal_arm_is_not_refused_by_this_rule(monkeypatch):
    state = _state("rehearsal")
    reached = []

    def stop_after_the_rule(_state):
        reached.append("apply_frozen_purpose")
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=418, content={"error": "stopped by the test after the rule"})

    monkeypatch.setattr(protocol_start_service, "apply_frozen_purpose", stop_after_the_rule)
    token = DEDICATED_MOCK_START.set(True)
    try:
        result = await _plain_start(state)
    finally:
        DEDICATED_MOCK_START.reset(token)

    assert reached == ["apply_frozen_purpose"]
    assert result.status_code == 418


@pytest.mark.asyncio
@pytest.mark.parametrize("armed", [None, "hardware_system_test", "main"])
async def test_other_arms_are_not_refused_by_the_rehearsal_rule(monkeypatch, armed):
    state = _state(armed)
    reached = []

    def stop_after_the_rule(_state):
        reached.append("apply_frozen_purpose")
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=418, content={"error": "stopped by the test after the rule"})

    monkeypatch.setattr(protocol_start_service, "apply_frozen_purpose", stop_after_the_rule)
    result = await _plain_start(state)

    assert reached == ["apply_frozen_purpose"]
    assert result.status_code == 418


@pytest.mark.parametrize(
    "vr_mode, policy",
    [("emulator", "synthetic_test_strict"), ("real", "descriptive_only")],
)
def test_every_aliasing_start_is_refresh_managed(vr_mode, policy):
    config = refresh_procedure_config(
        "aliasing_nyquist_proof", ProtocolStartPayload(), vr_selected_mode=vr_mode
    )
    assert config == {"phase6b_nonformal_enabled": True, "quest_refresh_policy": policy}
    # An explicit False in the payload no longer makes an unmanaged Run.
    config = refresh_procedure_config(
        "aliasing_nyquist_proof",
        ProtocolStartPayload(phase6b_nonformal_enabled=False),
        vr_selected_mode=vr_mode,
    )
    assert config["phase6b_nonformal_enabled"] is True


def test_an_explicit_policy_in_the_payload_is_kept():
    config = refresh_procedure_config(
        "aliasing_nyquist_proof",
        ProtocolStartPayload(quest_refresh_policy="synthetic_test_strict"),
        vr_selected_mode="emulator",
    )
    assert config["quest_refresh_policy"] == "synthetic_test_strict"


def test_the_phase6b_environment_switch_is_gone():
    assert "PHASE6B_NONFORMAL_PROTOCOL_ENABLED" not in inspect.getsource(protocol_bridge)
    assert "phase6b_protocol_enabled" not in inspect.getsource(protocol_bridge)
    assert "phase6b_protocol_enabled" not in inspect.getsource(protocol_start_service)
