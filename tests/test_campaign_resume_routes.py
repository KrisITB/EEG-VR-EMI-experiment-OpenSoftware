"""N2: pin the Main re-arm block-first ordering and the pair-state broadcast (D-70)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.tier1


def test_main_rearm_under_an_active_block_is_refused_and_never_calls_pair_state_continue(monkeypatch):
    """D-70: the Main re-arm is refused (409) under an unresolved not-valid block, before any Arm
    attempt. (D-158, Option 1: a CONTACT block no longer refuses the operator's Resume; the one
    Resume clears it, tests/test_opt1_main_one_resume.py. A not-valid block keeps "Repeat the pair".)"""
    import main
    import eeg.routes_arm as routes_arm
    import eeg.routes_campaign as routes_campaign
    from eeg.protocol_execution import boundary_contact

    calls = []

    async def spy(*args, **kwargs):
        calls.append(1)
        return {}

    def no_arm(*a, **k):
        raise AssertionError("no Arm attempt may run for a refused re-arm")

    monkeypatch.setattr(routes_campaign, "run_pair_state_continue", spy)
    monkeypatch.setattr(routes_arm, "attempt_arm", no_arm)
    monkeypatch.setitem(main.state.main_collection_controller._state, "state", "paused_by_gate")
    monkeypatch.setattr(
        boundary_contact,
        "active_block",
        lambda _b: {"channels": ["CH03"], "rule": "postflight_policy", "next_action": "re-gel",
                    "kind": "post_scan_not_valid"},
    )
    response = TestClient(main.app).post("/api/arm", json={"purpose": "main"})
    assert response.status_code == 409
    assert response.json()["reason_code"] == "rearm_resume_refused"
    assert "boundary-contact block" in response.json()["error"]
    assert calls == [], "the pair-state Continue must not run under an unresolved block"


def test_successful_pair_state_continue_broadcasts_pair_state(monkeypatch):
    import eeg.routes_pair_state as routes_pair_state
    from eeg.api_models import PairStateContinuePayload

    async def fake_attempts(*_a, **_k):
        return {"pair_state": "run_collection", "precheck_attempts": 1}

    monkeypatch.setattr(routes_pair_state, "_continue_then_run_precheck_attempts", fake_attempts)
    state = SimpleNamespace(
        protocols=SimpleNamespace(
            pair_state_machine=SimpleNamespace(state=SimpleNamespace(value="paused")),
            recorded_pair_input_config=lambda: (None, None),
        )
    )
    broadcasts = []

    async def broadcast():
        broadcasts.append(1)

    result = asyncio.run(
        routes_pair_state.run_pair_state_continue(
            state,
            object(),
            PairStateContinuePayload(ack_warning=True, hypothesis_name="aliasing_nyquist_proof"),
            {},
            broadcast=broadcast,
        )
    )
    assert result["pair_state"] == "run_collection"
    assert broadcasts == [1]
