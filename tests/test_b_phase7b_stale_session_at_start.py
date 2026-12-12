"""Run-check redesign B, phase 7 step (b): no "Un-arm and reset" button, so a
campaign Start replaces a frozen pre-run checks session that no longer fits.

Phase 7 step (b) removes the operator's "Un-arm and reset" (PM ruling: no Arm
step anywhere, a single Resume). Before, it was the only way to drop a frozen
session. Without it, a session frozen for an earlier campaign stays frozen for
the life of the server, and a later Start reused it as is (phase 5). Three
cases would then be dead ends or wrong records:

* a technical-validation session, then a Main Start: Main admission refuses
  "not made for purpose 'main'" (``main_admission_arm_refusal``) and nothing on
  the page can clear it;
* ``config/study_config.yaml`` edited between campaigns: Main refuses, a
  technical-validation Run records the old configuration fingerprint;
* a re-sign between campaigns: every Run records the old signature id.

The successor rule (old -> successor: "A session already frozen is left as it
is", ``tests/test_b_phase5_pre_run_checks_at_run_start.py``
``test_a_frozen_session_is_left_as_it_is``, still holds for a session that
fits): a campaign Start, with no campaign paused or running, drops a frozen
session whose purpose, configuration fingerprint or signature id differs from
the live one, and then makes a fresh one as for no session. A paused campaign
keeps its session (it continues only through Resume, D-70).
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from eeg import routes_campaign
from eeg import run_start_checks as rsc

# The real needs_pre_run_session (conftest's phase-5 stand-in reports False everywhere).
pytestmark = pytest.mark.real_pre_run_checks


class _Store:
    def __init__(self, manifest=None):
        self.manifest = manifest
        self.cleared = 0

    def current(self):
        return self.manifest

    def clear_for_restart(self):
        self.cleared += 1
        self.manifest = None


class _Rearm:
    def __init__(self, paused=None, running=None):
        self._paused = paused
        self._running = running

    def paused_purpose(self):
        return self._paused

    def running_refusal(self):
        return self._running


def _manifest(purpose="hardware_system_test", config="cfg-1", signature="sig-1"):
    return SimpleNamespace(
        configuration={"purpose": purpose},
        config_fingerprint=config,
        signature_id=signature,
    )


class _Purpose:
    def __init__(self, refuse=False):
        self.cleared = 0
        self.refuse = refuse

    def clear(self):
        if self.refuse:
            raise RuntimeError("an attempt is active")
        self.cleared += 1
        return {}


def _state(manifest, rearm=None, purpose=None):
    return SimpleNamespace(
        arm_manifest_store=_Store(manifest), campaign_rearm=rearm or _Rearm(),
        acquisition_purpose=purpose or _Purpose(),
    )


def _live(monkeypatch, config="cfg-1", signature="sig-1"):
    monkeypatch.setattr(rsc, "_live_config_fingerprint", lambda: config)
    monkeypatch.setattr(rsc, "_live_signature_id", lambda _state: signature)


def test_a_session_that_fits_is_kept(monkeypatch):
    _live(monkeypatch)
    state = _state(_manifest())

    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.arm_manifest_store.cleared == 0
    assert rsc.needs_pre_run_session(state, "hardware_system_test") is False


def test_a_session_made_for_another_purpose_is_dropped(monkeypatch):
    _live(monkeypatch)
    state = _state(_manifest(purpose="hardware_system_test"))

    reason = rsc.release_stale_pre_run_session(state, "main")

    assert reason is not None and "purpose" in reason
    assert state.arm_manifest_store.cleared == 1
    # The Start then makes a fresh session, as for no session.
    assert rsc.needs_pre_run_session(state, "main") is True


def test_a_session_on_an_older_configuration_is_dropped(monkeypatch):
    _live(monkeypatch, config="cfg-2")
    state = _state(_manifest(config="cfg-1"))

    reason = rsc.release_stale_pre_run_session(state, "hardware_system_test")

    assert reason is not None and "configuration" in reason
    assert state.arm_manifest_store.cleared == 1


def test_a_session_under_an_older_signature_is_dropped(monkeypatch):
    _live(monkeypatch, signature="sig-2")
    state = _state(_manifest(signature="sig-1"))

    reason = rsc.release_stale_pre_run_session(state, "hardware_system_test")

    assert reason is not None and "signature" in reason
    assert state.arm_manifest_store.cleared == 1


def test_an_unreadable_live_signature_or_configuration_drops_nothing(monkeypatch):
    # Not known is not "different": the Start's own signature and configuration
    # refusals decide that case, as before.
    _live(monkeypatch, config=None, signature=None)
    state = _state(_manifest())

    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.arm_manifest_store.cleared == 0


def test_a_paused_campaign_keeps_its_session_even_when_it_no_longer_fits(monkeypatch):
    _live(monkeypatch, config="cfg-2", signature="sig-2")
    state = _state(_manifest(), rearm=_Rearm(paused="hardware_system_test"))

    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.arm_manifest_store.cleared == 0


def test_a_running_campaign_keeps_its_session(monkeypatch):
    _live(monkeypatch, config="cfg-2")
    state = _state(_manifest(), rearm=_Rearm(running="a campaign is running"))

    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.arm_manifest_store.cleared == 0


def test_no_session_and_rehearsal_are_left_alone(monkeypatch):
    _live(monkeypatch)
    empty = _state(None)
    assert rsc.release_stale_pre_run_session(empty, "hardware_system_test") is None
    assert empty.arm_manifest_store.cleared == 0

    rehearsal = _state(_manifest(purpose="hardware_system_test"))
    assert rsc.release_stale_pre_run_session(rehearsal, "rehearsal") is None
    assert rehearsal.arm_manifest_store.cleared == 0


def test_the_campaign_start_drops_a_stale_session_under_the_arm_lock_before_deciding():
    source = inspect.getsource(routes_campaign)
    lock_at = source.index("arm_lock.acquire(blocking=False)")
    release_at = source.index("run_start_checks.release_stale_pre_run_session")
    decide_at = source.index("if run_start_checks.needs_pre_run_session(state, payload.purpose):")
    assert lock_at < release_at < decide_at


def test_a_dropped_session_also_clears_the_acquisition_purpose_it_left(monkeypatch):
    # As the removed "Un-arm and reset" did (D-64): the next session sets its own
    # acquisition purpose, so a purpose left by the earlier session cannot refuse it.
    _live(monkeypatch)
    state = _state(_manifest(purpose="hardware_system_test"))
    assert rsc.release_stale_pre_run_session(state, "main") is not None
    assert state.acquisition_purpose.cleared == 1

    kept = _state(_manifest())
    assert rsc.release_stale_pre_run_session(kept, "hardware_system_test") is None
    assert kept.acquisition_purpose.cleared == 0


def test_a_purpose_that_cannot_be_cleared_does_not_stop_the_drop(monkeypatch):
    _live(monkeypatch)
    state = _state(_manifest(purpose="hardware_system_test"), purpose=_Purpose(refuse=True))
    assert rsc.release_stale_pre_run_session(state, "main") is not None
    assert state.arm_manifest_store.cleared == 1


class _Untouchable:
    """Pair-state or headset stand-in: any attribute read is recorded and fails."""

    def __init__(self, name):
        self.name = name
        self.touched = []

    def __getattr__(self, attr):
        self.touched.append(attr)
        raise AssertionError(f"release_stale_pre_run_session touched {self.name}.{attr}")


def test_a_dropped_session_touches_no_pair_state_and_no_headset(monkeypatch):
    # PM ruling (7b question 2): pair state is never reset silently, and a prepared
    # headset is never left behind by the release unnoticed. The release reads and
    # writes only the frozen session and the acquisition purpose: the pair state
    # stays for the Run start's own pair rule (Stopped/Paused refuses,
    # ProtocolRunManager.start) and the campaign's own logged reset; the headset
    # stays as Connect / the last restore left it, for the Start's own headset check
    # (routes_arm.headset_prepared_refusal) and each Run's own start.
    _live(monkeypatch)
    protocols, quest, conductor = _Untouchable("protocols"), _Untouchable("quest"), _Untouchable("conductor")
    protocols.active_run = None  # [EEG] review F4: the one protocols field the release reads
    state = _state(_manifest(purpose="hardware_system_test"))
    state.protocols = protocols
    state.quest = quest
    state.protocol_conductor = conductor
    assert rsc.release_stale_pre_run_session(state, "main") is not None
    assert state.arm_manifest_store.cleared == 1
    assert protocols.touched == [] and quest.touched == [] and conductor.touched == []


def test_the_release_names_no_pair_or_headset_action():
    source = inspect.getsource(rsc.release_stale_pre_run_session)
    body = source.split('"""', 2)[2]  # the code after the docstring
    for name in ("pair_state", "restart_pair", "pause_pair", "restore_headset", "quest", "headset", "attempt_budget"):
        assert name not in body, name



# ---------------------------------------------------------------- [EEG] review of 7b
class _SelectedPurpose:
    """Acquisition purpose double with a selected value (status/clear)."""

    def __init__(self, selected, refuse=False):
        self.selected = selected
        self.refuse = refuse
        self.cleared = 0

    def status(self):
        return {"purpose": self.selected}

    def clear(self):
        if self.refuse:
            raise RuntimeError("Acquisition purpose is immutable during an active attempt")
        self.cleared += 1
        self.selected = None
        return {}


def test_f1_no_session_and_a_leftover_mock_run_purpose_is_cleared(monkeypatch):
    # [EEG] review F1: a Mock Run selects PIPELINE_TEST and nothing clears it. With no
    # frozen session the release used to return early, the Start froze a hardware system
    # test session, and every Run of the campaign was refused
    # acquisition_purpose_disagrees_with_arm until the server restarted.
    _live(monkeypatch)
    state = _state(None, purpose=_SelectedPurpose("PIPELINE_TEST"))
    reason = rsc.release_stale_pre_run_session(state, "hardware_system_test")
    assert reason is not None and "PIPELINE_TEST" in reason
    assert state.acquisition_purpose.cleared == 1
    assert state.arm_manifest_store.cleared == 0  # no session to drop


def test_f1_a_fitting_session_with_a_disagreeing_leftover_purpose_clears_the_purpose_only(monkeypatch):
    _live(monkeypatch)
    state = _state(_manifest(), purpose=_SelectedPurpose("PIPELINE_TEST"))
    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is not None
    assert state.acquisition_purpose.cleared == 1
    assert state.arm_manifest_store.cleared == 0


def test_f1_an_agreeing_none_or_main_purpose_is_left_alone(monkeypatch):
    _live(monkeypatch)
    for selected in ("TECHNICAL_VALIDATION", None, "MAIN_EXPERIMENT"):
        state = _state(None, purpose=_SelectedPurpose(selected))
        assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None, selected
        assert state.acquisition_purpose.cleared == 0, selected
    main = _state(None, purpose=_SelectedPurpose("MAIN_EXPERIMENT"))
    assert rsc.release_stale_pre_run_session(main, "main") is None
    assert main.acquisition_purpose.cleared == 0


def test_f1_an_active_attempt_keeps_the_purpose_and_the_run_start_says_so(monkeypatch):
    _live(monkeypatch)
    state = _state(None, purpose=_SelectedPurpose("PIPELINE_TEST", refuse=True))
    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.acquisition_purpose.selected == "PIPELINE_TEST"


def test_f1_a_paused_or_running_campaign_keeps_the_leftover_purpose(monkeypatch):
    _live(monkeypatch)
    for rearm in (_Rearm(paused="hardware_system_test"), _Rearm(running="a campaign is running")):
        state = _state(None, rearm=rearm, purpose=_SelectedPurpose("PIPELINE_TEST"))
        assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
        assert state.acquisition_purpose.cleared == 0


def test_f4_a_plain_run_recording_outside_a_campaign_keeps_the_session_and_the_purpose(monkeypatch):
    # [EEG] review F4: a plain technical-validation Run recording outside a campaign is
    # neither paused nor running in the campaign's sense; the release must not drop its
    # session or purpose under it.
    _live(monkeypatch, config="cfg-2")
    state = _state(_manifest(config="cfg-1"), purpose=_SelectedPurpose("PIPELINE_TEST"))
    state.protocols = SimpleNamespace(active_run=object())
    assert rsc.release_stale_pre_run_session(state, "hardware_system_test") is None
    assert state.arm_manifest_store.cleared == 0
    assert state.acquisition_purpose.cleared == 0
