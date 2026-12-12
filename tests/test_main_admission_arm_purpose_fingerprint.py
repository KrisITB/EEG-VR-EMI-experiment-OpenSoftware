"""2a-M6 (final review 2026-09-29): Main admission must refuse unless the
frozen Arm manifest's purpose is ``main`` AND its config_fingerprint equals
the live study-config fingerprint. Emulators / stubs only, no hardware."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import eeg.protocol_start_service as pss


def _state(purpose, fingerprint):
    manifest = SimpleNamespace(
        configuration={"purpose": purpose} if purpose is not None else {},
        config_fingerprint=fingerprint,
    )
    return SimpleNamespace(arm_manifest_store=SimpleNamespace(current=lambda: manifest))


def _run(state, monkeypatch, *, purpose="MAIN_EXPERIMENT", live="fp-live"):
    monkeypatch.setattr(pss.study_config, "fingerprint", lambda: live)
    # Readiness evaluation is not what is under test: stub it to pass so a
    # refusal can only come from the new Arm purpose/fingerprint check.
    monkeypatch.setattr(pss, "build_readiness_checks", lambda s, b: {"connections": None, "device_liveness": None, "policy": None})
    monkeypatch.setattr(
        pss,
        "evaluate_continue_readiness",
        lambda **kw: {"passed": True, "reasons": [], "evidence": {"pair_binding": kw["pair_binding"]}},
    )
    return pss._require_full_readiness_before_collection(
        state, None, hypothesis_name="h", run_id="r1",
        scientific_purpose=purpose, require_arm_manifest=True,
    )


def test_main_refused_when_arm_purpose_is_hardware_system_test(monkeypatch):
    ok, resp = _run(_state("hardware_system_test", "fp-live"), monkeypatch)
    assert ok is False
    assert resp.status_code == 409
    assert b"purpose" in resp.body


def test_main_refused_when_arm_purpose_missing(monkeypatch):
    ok, resp = _run(_state(None, "fp-live"), monkeypatch)
    assert ok is False and resp.status_code == 409


def test_main_refused_when_arm_fingerprint_differs_from_live(monkeypatch):
    ok, resp = _run(_state("main", "fp-old"), monkeypatch, live="fp-live")
    assert ok is False
    assert resp.status_code == 409
    assert b"fingerprint" in resp.body


def test_main_refused_when_live_fingerprint_unresolvable(monkeypatch):
    def boom():
        raise pss.study_config.StudyConfigError("bad config")

    monkeypatch.setattr(pss, "build_readiness_checks", lambda s, b: {"connections": None, "device_liveness": None, "policy": None})
    monkeypatch.setattr(
        pss, "evaluate_continue_readiness",
        lambda **kw: {"passed": True, "reasons": [], "evidence": {"pair_binding": kw["pair_binding"]}},
    )
    monkeypatch.setattr(pss.study_config, "fingerprint", boom)
    ok, resp = pss._require_full_readiness_before_collection(
        _state("main", "fp-live"), None, hypothesis_name="h", run_id="r1",
        scientific_purpose="MAIN_EXPERIMENT", require_arm_manifest=True,
    )
    assert ok is False and resp.status_code == 409
    assert b"main_admission_config_unavailable" in resp.body


def test_main_admitted_when_arm_is_main_and_fingerprint_matches(monkeypatch):
    ok, evidence = _run(_state("main", "fp-live"), monkeypatch)
    assert ok is True
    assert evidence["pair_binding"]["scientific_purpose"] == "MAIN_EXPERIMENT"


@pytest.mark.parametrize("purpose", ["TECHNICAL_VALIDATION", "PIPELINE_TEST"])
def test_non_main_purposes_keep_existing_behaviour(monkeypatch, purpose):
    # A rehearsal Arm with a different fingerprint is not a Main admission;
    # the new check must not change non-Main starts.
    ok, _ = _run(_state("rehearsal", "fp-old"), monkeypatch, purpose=purpose)
    assert ok is True


# F7 (PR #312 review) had two route-level tests that drove the hidden route POST main-run/start. That route is
# removed (PM pm165); the admission refusals above are the function-level checks every Main start goes through
# (start_protocol_use_case, the controller's door).
