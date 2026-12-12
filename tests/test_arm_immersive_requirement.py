"""Arm's immersive requirement is satisfied by the NEWEST D-50 headset response
check record for the current headset serial and source showing the immersive
entry verified and the white screen seen (D-57, 2026-10-10; this replaces the
retired separate "Headset immersive check" record -- no second record type).
Since audit row 5 "B" (2026-11-15, TV and Main) Arm reports this as
information only and never refuses for it; each Run checks the headset at its
start (``tests/test_run_start_headset_gate.py``).

Doubles and emulators only: nothing here talks to a real headset, the EEG
board, or port 8000. Records are written to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import vr.refresh_response_check as rrc

pytestmark = [pytest.mark.tier1, pytest.mark.real_immersive_requirement]

SERIAL = "quest-A"
FIX = "press the headset response check on Preparation (step 4)"
_VALUES = [0.4, 0.5, 0.6, 0.43, 1.0, 0.55, 0.62, 0.7, 0.45, 0.52, 0.9, 0.48]


class _WriteState:
    def __init__(self, serial: str, emulated: bool) -> None:
        self.quest = type("Q", (), {"is_emulator_enabled": emulated})()
        self.vr_device = type("D", (), {"state": type("S", (), {"hardware_identifier": serial, "emulated": emulated})()})()


def _write(root, source="hardware", serial=SERIAL, *, entry_verified=True, white_seen=True,
           at="2026-10-10T10:00:00+00:00", complete=True, failed_stage=None, session=None):
    """One D-50 record, written by the real writer."""
    state = _WriteState(serial, source == "emulator")
    if session is None:
        session = {"check_id": "d50check-x", "entry_verified": entry_verified, "exit": "confirmed", "steps": []}
        session["white"] = None
        if white_seen is not None:
            session["white"] = {"seen": white_seen, "fraction_white": 1.0 if white_seen else 0.0,
                                "mean_brightness": 255.0, "screenshot_path": None}
    if complete:
        rrc.write_headset_response_check_record(
            [{"from_hz": 72, "to_hz": 120, "settle_s": v} for v in _VALUES],
            rrc.evaluate_headset_response_measurements(_VALUES),
            state=state, data_root=root, timestamp=at, immersive_session=session,
        )
    else:
        rrc.write_headset_response_check_record(
            [], None, state=state, data_root=root, timestamp=at, complete=False,
            failed_stage=failed_stage, error="x", failed_transition=None, immersive_session=session,
        )


def _refusal(root, source="hardware", serial=SERIAL):
    return rrc.immersive_requirement_refusal_text(serial, source, data_root=root)


class _Quest:
    def __init__(self, emulator: bool) -> None:
        self.is_emulator_enabled = emulator


class _VrState:
    def __init__(self, serial) -> None:
        self.hardware_identifier = serial
        self.active_source = type("S", (), {"value": "hardware"})()


class _VrDevice:
    def __init__(self, serial) -> None:
        self.state = _VrState(serial)


class _State:
    def __init__(self, *, emulator: bool, serial=SERIAL) -> None:
        self.quest = _Quest(emulator)
        self.vr_device = _VrDevice(serial)
        self.eeg_device = _VrDevice("BOARD-A")


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(rrc, "DEFAULT_RECORD_ROOT", tmp_path)
    return tmp_path


def test_no_record_refuses_with_the_fix_named(root):
    text = _refusal(root)
    # B phase 7b (old -> successor): startswith("Arm is refused") -> the pre-run checks prefix.
    assert text and FIX in text and text.startswith("The pre-run checks do not pass: ")


def test_no_headset_identity_refuses(root):
    text = rrc.immersive_requirement_refusal_text(None, "hardware", data_root=root)
    assert text and text.startswith("The pre-run checks do not pass: ") and "identity" in text


def test_record_with_entry_verified_and_white_seen_is_accepted_without_expiry(root):
    _write(root, at="2020-01-01T00:00:00+00:00")
    assert _refusal(root) is None


def test_hardware_record_is_refused_for_an_emulator_arm_and_vice_versa(root):
    _write(root, "hardware")
    assert FIX in (_refusal(root, "emulator") or "")
    _write(root, "emulator", serial="SYNTH-QUEST2-USB")
    assert _refusal(root, "hardware", "SYNTH-QUEST2-USB") is not None
    assert _refusal(root, "emulator", "SYNTH-QUEST2-USB") is None


def test_an_incomplete_record_that_stopped_at_the_white_check_refuses_and_names_the_stage(root):
    _write(root, white_seen=False, complete=False, failed_stage="white-screen check")
    text = _refusal(root)
    assert text and FIX in text and "white-screen check" in text


def test_entry_not_verified_refuses(root):
    _write(root, entry_verified=False, white_seen=None, complete=False, failed_stage="immersive entry failed at stage 'permission_prompt'")
    text = _refusal(root)
    assert text and "permission_prompt" in text


def test_an_incomplete_record_that_failed_later_still_satisfies_when_entry_and_white_were_seen(root):
    """The requirement is the immersive entry and the white screen; a twelve-change
    failure after both is the D-50 row's own business, not a second reason to
    refuse for the immersive requirement."""
    _write(root, complete=False, failed_stage="no report within the bounded window")
    assert _refusal(root) is None


def test_a_record_written_before_d57_has_no_white_result_and_does_not_satisfy_it(root):
    _write(root, session={"check_id": "old", "entry_stage": "verified", "exit": "confirmed", "steps": []})
    text = _refusal(root)
    assert text and "predates" in text


def test_newest_record_decides_pass_then_failure_refuses(root):
    _write(root, at="2026-10-10T10:00:00+00:00")
    _write(root, white_seen=False, complete=False, failed_stage="white-screen check", at="2026-10-10T11:00:00+00:00")
    text = _refusal(root)
    assert text and "white-screen check" in text


def test_newest_record_decides_failure_then_pass_accepts(root):
    _write(root, white_seen=False, complete=False, failed_stage="white-screen check", at="2026-10-10T10:00:00+00:00")
    _write(root, at="2026-10-10T11:00:00+00:00")
    assert _refusal(root) is None


def test_a_corrupt_newest_record_file_refuses_even_though_an_older_pass_exists(root):
    """eeg-review F3: fail closed. The newest valid record used to decide, so a
    newer record that failed its digest was skipped and an older pass was
    trusted."""
    _write(root, at="2026-10-10T10:00:00+00:00")
    assert _refusal(root) is None
    newer = root / SERIAL / "20261010T110000Z.json"
    newer.write_text("{not json", encoding="utf-8")
    text = _refusal(root)
    assert text and "could not be read or failed its digest" in text and newer.name in text and FIX in text
    # a tampered (digest-failing) newest record behaves the same
    newer.unlink()
    _write(root, at="2026-10-10T12:00:00+00:00")
    assert _refusal(root) is None
    import json as _json

    path = next(p for p in (root / SERIAL).glob("*.json") if "T120000" in p.name)
    body = _json.loads(path.read_text())
    body["slowest_settle_s"] = 0.0001
    path.write_text(_json.dumps(body))
    assert "failed its digest" in (_refusal(root) or "")


def test_one_source_determination_for_the_writer_and_arm(root):
    """eeg-review F4: the record writer and Arm's source lookup share one helper,
    so a headset the writer stamps ``emulated`` is an emulator source for Arm too."""
    from vr.immersive_check_routes import source_of

    class _Q:
        is_emulator_enabled = False

    class _Dev:
        state = type("S", (), {"hardware_identifier": SERIAL, "emulated": True})()

    state = type("St", (), {"quest": _Q(), "vr_device": _Dev()})()
    assert rrc.source_of_state(state) == "emulator"
    assert source_of(state) == "emulator"
    state.vr_device.state.emulated = False
    assert rrc.source_of_state(state) == source_of(state) == "hardware"


def test_record_for_a_different_headset_serial_is_refused(root):
    _write(root, serial="quest-B")
    assert _refusal(root) is not None


def _arm_state(vr_source):
    state = _State(emulator=(vr_source == "emulator"))
    state.vr_device.state.active_source.value = vr_source
    state.eeg_device.state.active_source.value = "emulator"

    class _Budget:
        exhausted = False

        def consume(self):
            pass

    class _Store:
        def current(self):
            return None

    state.arm_attempt_budget, state.arm_manifest_store = _Budget(), _Store()
    return state


def test_arm_never_refuses_for_the_record_for_any_purpose_or_source(root, monkeypatch):
    """Audit row 5 "B" (2026-11-15, TV and Main): a missing headset response check
    record no longer refuses Arm for any purpose or VR source (it was refused for
    hardware_system_test/main and for a hardware-source rehearsal before)."""
    import eeg.routes_arm as routes_arm
    from eeg.api_models import ArmSequencePayload

    assert routes_arm.IMMERSIVE_CHECK_ARM_PURPOSES == ("hardware_system_test", "main")
    monkeypatch.setattr(routes_arm, "build_readiness_checks", lambda state, bfm: {})

    def _arm(vr_source, purpose):
        try:
            return routes_arm.attempt_arm(_arm_state(vr_source), object(), ArmSequencePayload(purpose=purpose))
        except Exception as exc:  # past the requirement the bare double fails elsewhere
            return ("past", exc)

    for vr_source, purpose in (("emulator", "hardware_system_test"), ("emulator", "main"),
                               ("hardware", "rehearsal"), ("emulator", "rehearsal")):
        outcome = _arm(vr_source, purpose)
        assert not (outcome[0] == 409 and FIX in str(outcome[1])), (vr_source, purpose, outcome)
        assert "do not pass: there is no headset response check" not in str(outcome[1])


def test_synthetic_harness_arm_gate_is_not_blocked_by_the_requirement(root):
    """eeg.testing.arm_gate (purpose=rehearsal, emulator VR) never gets the
    immersive-check refusal text."""
    from eeg.testing.arm_gate import ArmGateRefused, activate_emulators, build_standalone_emulator_arm_session, require_rehearsal_arm
    import asyncio

    state, bfm = build_standalone_emulator_arm_session()
    asyncio.run(activate_emulators(state))
    try:
        require_rehearsal_arm(state, bfm)
    except ArmGateRefused as exc:
        assert FIX not in str(exc)


def test_arm_goes_on_past_a_missing_record_into_the_attempt(root, monkeypatch):
    """Audit row 5 "B": with no record on file Arm is no longer refused before the
    attempt budget; it goes on into the attempt (one press consumed)."""
    import eeg.routes_arm as routes_arm
    from eeg.routes_arm import attempt_arm
    from eeg.api_models import ArmSequencePayload

    monkeypatch.setattr(routes_arm, "build_readiness_checks", lambda state, bfm: {})

    class _Budget:
        exhausted = False
        consumed = 0

        def consume(self):
            self.consumed += 1

    class _Store:
        def current(self):
            return None

    assert _refusal(root) is not None  # nothing on record
    for purpose in ("hardware_system_test", "main"):
        state = _State(emulator=False)
        state.arm_attempt_budget, state.arm_manifest_store = _Budget(), _Store()
        try:
            status, body = attempt_arm(state, object(), ArmSequencePayload(purpose=purpose))
            assert not (status == 409 and FIX in str(body)), (purpose, status, body)
        except Exception:  # noqa: BLE001 -- past the requirement the bare double fails elsewhere
            pass
        assert state.arm_attempt_budget.consumed == 1, purpose


def test_emulator_mode_app_produces_a_passing_emulator_record_and_arm_gets_past_the_requirement(root, monkeypatch):
    """Real app in emulator mode through TestClient: POST the D-50 check (which
    now includes the entry and the white screen). Audit row 5 "B": Arm
    (hardware_system_test) is NOT refused BEFORE it (the missing record is
    information only), and AFTER it the information line is gone."""
    from main import app, state

    # D-66: the headset is prepared at connect (the software lane wires that
    # call); here the test does it, with the marker kept out of ``data/``.
    monkeypatch.setattr("vr.quest_control.VR_DIAGNOSTICS_DIR", root / "vr_diagnostics")
    with TestClient(app) as client:
        assert client.post("/api/devices/vr/mode", json={"selected_mode": "emulator"}).status_code == 200
        assert state.quest.preparation.prepare().ready
        url = "/api/pre-run/headset-response-check"
        before = client.post("/api/arm/restart", json={"ack_warning": True})
        assert before.status_code == 200, before.text

        first = client.post("/api/arm", json={"purpose": "hardware_system_test"})
        assert not (first.status_code == 409 and FIX in first.text), first.text
        assert first.status_code == 200, first.text
        assert first.json()["headset_response_check_advisory"]["required_at_arm"] is False
        client.post("/api/arm/restart", json={"ack_warning": True})

        ran = client.post(url)
        assert ran.status_code == 200, ran.text
        shown = client.get(url).json()
        assert shown["done"] is True, shown
        assert shown["record"]["emulated"] is True
        assert shown["record"]["immersive_session"]["white"]["seen"] is True

        arm = client.post("/api/arm", json={"purpose": "hardware_system_test"})
        assert not (arm.status_code == 409 and FIX in arm.text), arm.text
        assert arm.status_code == 200, arm.text
        assert "headset_response_check_advisory" not in arm.json()
        client.post("/api/arm/restart", json={"ack_warning": True})
