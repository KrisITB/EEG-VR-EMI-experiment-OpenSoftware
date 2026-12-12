"""Audit row 5, decision "B" (human researcher, 2026-11-15, TV and Main): "Stop
requiring it at Arm, as you did for the contact check. Each Run's own headset
check at its start becomes the gate."

At Arm (and so at Re-arm, which calls the same ``attempt_arm``) a missing or
failed headset response check record no longer refuses: it is reported as
information only (``headset_response_check_advisory``). What still refuses:

* the D-66 headset-prepared gate (a headset that is not on the cable / not
  prepared at Connect) -- a connection fact, not a record fact;
* Arm step 6 (the signed refresh-settling line, audit row 12) -- unchanged here.

Quest emulator and doubles only: no hardware, no port 8000. Records go to tmp_path.
"""

from __future__ import annotations

import pytest

import vr.refresh_response_check as rrc
from vr.quest_control import CommandResult, QuestService

pytestmark = [pytest.mark.tier1, pytest.mark.real_immersive_requirement]

SERIAL = "quest-A"
PURPOSES = ["hardware_system_test", "main"]


class _NoDeviceRunner:
    def run(self, args):
        cmd = " ".join(str(a) for a in args)
        if "get-state" in cmd:
            return CommandResult(stdout="unknown\n", stderr="")
        if "devices -l" in cmd:
            return CommandResult(stdout="List of devices attached\n", stderr="")
        return CommandResult(stdout="", stderr="")


@pytest.fixture
def quest(tmp_path, monkeypatch):
    import vr.quest_control as qc

    monkeypatch.setattr(qc, "VR_DIAGNOSTICS_DIR", tmp_path / "vr_diag")
    q = QuestService(_NoDeviceRunner())
    q.set_emulator(True)
    q.emulator.screen_off_timeout_ms = 60000
    q.emulator.stay_on_while_plugged_in = 3
    return q


@pytest.fixture
def record_root(tmp_path, monkeypatch):
    root = tmp_path / "d50"
    monkeypatch.setattr(rrc, "DEFAULT_RECORD_ROOT", root)
    return root


def _arm_env(monkeypatch, quest, record_root):
    """``attempt_arm`` with every OTHER gate stubbed to pass, and the REAL
    headset-response-check reader pointed at an empty record root."""

    import eeg.routes_arm as ra
    from eeg.arm_sequence import ArmState

    class _Budget:
        exhausted = False
        consumed = 0

        def consume(self):
            self.consumed += 1

        def reset(self):
            pass

    class _Store:
        def current(self):
            return None

        def set_warnings(self, w):
            pass

        def set_headset_preparation(self, block):
            pass

    class _Result:
        manifest = None
        state = ArmState.ARMED

        def to_dict(self):
            return {"state": ArmState.ARMED.value}

    state = type("St", (), {})()
    state.quest = quest
    state.arm_attempt_budget, state.arm_manifest_store = _Budget(), _Store()
    monkeypatch.setattr(ra, "build_readiness_checks", lambda s, b: {
        "connections": None, "device_liveness": None, "policy": None, "protocol_readiness": None})
    monkeypatch.setattr(ra, "_device_modes", lambda s: ("emulator", "emulator"))
    monkeypatch.setattr(ra, "_setup_identity", lambda s, b: {})
    monkeypatch.setattr(ra, "_signed_settling_approval", lambda s, p: None)
    monkeypatch.setattr(ra, "build_step8_protocol_readiness_check", lambda *a, **k: None)
    monkeypatch.setattr(ra, "signature_refusal_content", lambda *a, **k: None)
    monkeypatch.setattr(ra, "headset_serial_of", lambda s: SERIAL)
    monkeypatch.setattr(ra, "source_of", lambda s: "emulator")
    monkeypatch.setattr(ra, "immersive_arm_refusal_text", rrc.immersive_requirement_refusal_text)
    monkeypatch.setattr(ra, "_arm_warnings", lambda b: [])
    monkeypatch.setattr(ra.study_config, "fingerprint", lambda: "fp")
    monkeypatch.setattr(ra, "resolve_run_timing", lambda **k: type("T", (), {"to_dict": lambda self: {}})())
    monkeypatch.setattr(ra, "run_arm_sequence", lambda **k: _Result())
    monkeypatch.setattr(ra, "persist_arm_headset_preparation", lambda block: None, raising=False)
    return ra, state


@pytest.mark.parametrize("purpose", PURPOSES)
def test_arm_with_no_headset_response_check_on_record_is_not_refused(monkeypatch, quest, record_root, purpose):
    from eeg.api_models import ArmSequencePayload

    assert quest.preparation.prepare().ready
    assert rrc.immersive_requirement_refusal_text(SERIAL, "emulator") is not None  # nothing on record
    ra, state = _arm_env(monkeypatch, quest, record_root)
    status, body = ra.attempt_arm(state, object(), ArmSequencePayload(purpose=purpose))
    assert status == 200, body
    assert "reason_code" not in body or body["reason_code"] != "immersive_check_required"
    advisory = body["headset_response_check_advisory"]
    assert advisory["required_at_arm"] is False
    assert "each Run checks the headset at its start" in advisory["message"]
    assert "Arm is refused" not in advisory["message"]
    assert "No headset response check has been run for it" in advisory["message"]
    assert state.arm_attempt_budget.consumed == 1  # it went on into the Arm sequence


@pytest.mark.parametrize("purpose", PURPOSES)
def test_newest_check_stopped_at_the_white_screen_is_information_only(monkeypatch, quest, record_root, purpose):
    from eeg.api_models import ArmSequencePayload

    state_w = type("W", (), {})()
    state_w.quest = type("Q", (), {"is_emulator_enabled": True})()
    state_w.vr_device = type("D", (), {"state": type("S", (), {"hardware_identifier": SERIAL, "emulated": True})()})()
    session = {"check_id": "x", "entry_verified": True, "exit": "confirmed", "steps": [],
               "white": {"seen": False, "fraction_white": 0.0, "mean_brightness": 0.0, "screenshot_path": None}}
    rrc.write_headset_response_check_record(
        [], None, state=state_w, data_root=record_root, timestamp="2026-11-15T10:00:00+00:00",
        complete=False, failed_stage="white_check", error="x", failed_transition=None, immersive_session=session,
    )
    assert quest.preparation.prepare().ready
    ra, state = _arm_env(monkeypatch, quest, record_root)
    status, body = ra.attempt_arm(state, object(), ArmSequencePayload(purpose=purpose))
    assert status == 200, body
    assert "white_check" in body["headset_response_check_advisory"]["message"]


def test_a_passing_check_on_record_leaves_no_advisory(monkeypatch, quest, record_root):
    from eeg.api_models import ArmSequencePayload

    monkeypatch.setattr("eeg.routes_arm.immersive_arm_refusal_text", lambda *a, **k: None)
    assert quest.preparation.prepare().ready
    ra, state = _arm_env(monkeypatch, quest, record_root)
    monkeypatch.setattr(ra, "immersive_arm_refusal_text", lambda *a, **k: None)
    status, body = ra.attempt_arm(state, object(), ArmSequencePayload(purpose="main"))
    assert status == 200 and "headset_response_check_advisory" not in body


@pytest.mark.parametrize("purpose", PURPOSES)
def test_a_headset_that_is_not_prepared_is_still_refused(monkeypatch, quest, record_root, purpose):
    """The connection fact stays a gate: the D-66 headset-prepared check refuses an
    unprepared / absent headset whatever the headset response check record says."""

    from eeg.api_models import ArmSequencePayload

    ra, state = _arm_env(monkeypatch, quest, record_root)  # never prepared
    status, body = ra.attempt_arm(state, object(), ArmSequencePayload(purpose=purpose))
    assert status == 409
    assert body["reason_code"] == "headset_not_prepared"
    assert body["error"].startswith("headset not prepared")
    assert state.arm_attempt_budget.consumed == 0
