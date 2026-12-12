"""D-70 kept (the human researcher, via PM comment 6903093879, 2026-11-15): "we assume
the same hardware is used on resume". A paused campaign keeps its signed protocol,
including its settling time, so the Preparation headset response check is REFUSED
while a campaign is paused (TV and Main), as before Lane D's "allowed while paused".
A refused check never changes the paused campaign's state.

Two guards Lane D added are kept because they also guard an overlap with nothing
paused: the check is refused while the pre-run checks are in progress, and Arm is refused while
the check drives the headset.

Emulators and doubles only: no board, no headset, no port 8000.
"""

from __future__ import annotations

import pytest

from tests.test_rearm_dead_ends import app_with_paused_campaign  # noqa: F401 (fixture)

pytestmark = pytest.mark.tier1

URL = "/api/pre-run/headset-response-check"
SAME_HARDWARE = (
    "Resume with the same EEG board and headset; no new headset check is needed. "
    "If the hardware changed, End this campaign and start a new one."
)


@pytest.fixture
def fake_check(monkeypatch):
    """The D-50 run itself is replaced (its own tests drive the emulator); this file is
    about WHEN the route lets it run."""

    import eeg.routes_pre_run as rp

    calls = []

    def _run(quest, *, state=None, send_exit=None, progress=None):
        calls.append(1)
        return {"complete": True, "blocked": False, "derived_window_s": 1.5}

    monkeypatch.setattr(rp, "run_headset_response_check_in_immersive", _run)
    monkeypatch.setattr(rp, "headset_response_identity", lambda _s: {"quest_serial": "QUEST-1"})
    return calls


def test_check_is_refused_while_a_tv_campaign_is_paused_and_its_state_is_untouched(
        app_with_paused_campaign, fake_check):  # noqa: F811
    client, _state, orch = app_with_paused_campaign
    before = orch._path.read_bytes()
    resp = client.post(URL)
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason"] == "run_active"
    assert SAME_HARDWARE in resp.json()["error"], resp.text
    assert "allowed while paused" not in resp.text
    assert fake_check == []
    assert orch._path.read_bytes() == before
    assert orch.status()["state"] == "paused"


def test_check_is_refused_while_a_main_collection_is_paused(
        app_with_paused_campaign, fake_check, monkeypatch):  # noqa: F811
    client, state, orch = app_with_paused_campaign
    orch._state["state"] = "ended"
    controller = state.main_collection_controller
    monkeypatch.setitem(controller._state, "state", "paused_by_operator")
    assert state.campaign_rearm.paused_purpose() == "main"
    resp = client.post(URL)
    assert resp.status_code == 409 and resp.json()["reason"] == "run_active"
    # Main has no "start a new one" (an ended Main collection is never started again).
    assert "Resume with the same EEG board and headset; no new headset check is needed." in resp.json()["error"]
    assert "start a new one" not in resp.json()["error"]
    assert fake_check == []


def test_the_paused_allowance_is_gone_from_the_shared_guards():
    """No caller can switch the paused allowance back on: the keyword is removed."""
    import inspect

    from eeg.routes_sandbox import sandbox_end_blocked_reason
    from vr.immersive_check_routes import headset_run_active_reason

    assert "allow_paused_campaign" not in inspect.signature(sandbox_end_blocked_reason).parameters
    assert "allow_paused_campaign" not in inspect.signature(headset_run_active_reason).parameters


# ------------------------------------------------------------- kept (non-paused overlap)
def test_check_is_refused_while_arming_with_nothing_paused(
        app_with_paused_campaign, fake_check, monkeypatch):  # noqa: F811
    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: None)
    monkeypatch.setattr(state, "campaign_active_purpose", lambda: None, raising=False)
    monkeypatch.setattr(state, "arm_in_progress", lambda: True)
    resp = client.post(URL)
    assert resp.status_code == 409 and resp.json()["reason"] == "arm_in_progress"
    assert fake_check == []


def test_arm_is_refused_while_the_check_is_running(app_with_paused_campaign, monkeypatch):  # noqa: F811
    """With nothing paused, a plain Arm press must not drive the headset underneath a
    running check (the guard Lane D added stays for this overlap)."""
    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: None)
    monkeypatch.setattr(state, "headset_response_check_running", lambda: True)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409 and resp.json()["reason_code"] == "headset_response_check_running"
