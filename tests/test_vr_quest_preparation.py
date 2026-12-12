"""D-66: the Quest is prepared once at connect (Guardian paused, stay-on 15,
proximity override), stays prepared through the headset check, Arm and every
Run, and is restored to the declared normal values on every exit path.

Emulator only (software commands over USB, D-39; no hardware)."""

from __future__ import annotations

import json

import pytest

from vr.quest_control import CommandResult, QuestService
from vr.quest_preparation import (
    QUEST_NORMAL_SETTINGS,
    TRACKING_MESSAGE_REASON,
    QuestPreparation,
)


class _NoDeviceRunner:
    def run(self, args):
        cmd = " ".join(str(a) for a in args)
        if "get-state" in cmd:
            return CommandResult(stdout="unknown\n", stderr="")
        if "devices -l" in cmd:
            return CommandResult(stdout="List of devices attached\n", stderr="")
        return CommandResult(stdout="", stderr="")


@pytest.fixture
def rig(tmp_path):
    quest = QuestService(_NoDeviceRunner())
    quest.set_emulator(True)
    quest.emulator.screen_off_timeout_ms = 60000
    quest.emulator.stay_on_while_plugged_in = 3
    prep = QuestPreparation(quest, marker_path=tmp_path / "headset_preparation.json")
    return quest, prep, tmp_path / "headset_preparation.json"


def _normal(quest):
    e = quest.emulator
    return (
        e.guardian_pause, e.stay_on_while_plugged_in, e.proximity_override, e.screen_off_timeout_ms,
    )


# --- the declared constant ----------------------------------------------------

def test_declared_normal_settings():
    assert QUEST_NORMAL_SETTINGS == {
        "guardian_pause": 0,
        "refresh_rate_property": 0,
        "proximity_override": False,
        "stay_on_while_plugged_in": 0,
        "screen_off_timeout_ms": 15000,
    }


# --- prepare ------------------------------------------------------------------

def test_prepare_applies_reads_back_and_writes_marker(rig):
    quest, prep, marker = rig
    result = prep.prepare()
    assert result.ready is True
    assert result.message == "headset prepared"
    e = quest.emulator
    assert (e.guardian_pause, e.stay_on_while_plugged_in, e.proximity_override) == (1, 15, True)
    assert e.wakefulness == "Awake"
    saved = json.loads(marker.read_text())
    assert saved["found"]["stay_on_while_plugged_in"] == 3
    assert saved["found"]["screen_off_timeout_ms"] == 60000
    assert saved["found"]["guardian_pause"] is None  # unset on a fresh headset
    assert saved["marker_time"]
    assert result.found["screen_off_timeout_ms"] == 60000
    assert result.readback == {"guardian_pause": 1, "refresh_rate_property": 0,
                               "stay_on_while_plugged_in": 15,
                               "proximity_override": True, "awake": True}


def test_prepare_does_not_touch_tracking(rig):
    quest, prep, _ = rig
    prep.prepare()
    assert quest.emulator.tracking_lost is False
    assert quest.emulator.immersive is False  # prepare only configures the headset


@pytest.mark.parametrize("setting", ["guardian_pause", "stay_on_while_plugged_in", "proximity_override"])
def test_prepare_readback_mismatch_is_not_ready_and_names_the_setting(rig, setting):
    quest, prep, marker = rig
    quest.emulator.inject_readback_fault(setting)
    result = prep.prepare()
    assert result.ready is False
    assert result.failed_setting == setting
    assert result.message == f"headset not prepared: {setting}"
    # Partly applied settings must be recoverable: the marker is kept.
    assert marker.exists()


class _StaysAsleep:
    """Runner wrapper: the headset ignores every wake (and proximity) and stays asleep."""

    def __init__(self, inner, quest):
        self.inner, self.quest = inner, quest

    def run(self, args):
        out = self.inner.run(args)
        self.quest.emulator.wakefulness = "Asleep"
        return out


def test_prepare_wakes_an_asleep_headset_via_the_flightdeck_wake(rig, monkeypatch):
    quest, prep, _ = rig
    quest.emulator.wakefulness = "Asleep"
    calls = []
    original = quest.wake
    monkeypatch.setattr(quest, "wake", lambda: calls.append(1) or original())
    result = prep.prepare()
    assert calls == [1]
    assert result.ready is True
    assert result.readback["awake"] is True
    assert quest.emulator.wakefulness == "Awake"


def test_prepare_fails_when_wake_command_errors(rig, monkeypatch):
    quest, prep, marker = rig
    monkeypatch.setattr(quest, "wake", lambda: {"status": "error", "message": "no device"})
    result = prep.prepare()
    assert result.ready is False
    assert result.failed_setting == "awake"
    assert result.message == "headset not prepared: awake"
    assert "did not wake" in result.detail
    assert json.loads(marker.read_text())["status"] == "applying"


def test_prepare_headset_that_stays_asleep_is_not_ready(rig, monkeypatch):
    import vr.quest_preparation as qp
    monkeypatch.setattr(qp, "WAKE_READBACK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(qp, "WAKE_POLL_INTERVAL_S", 0.01)
    quest, prep, marker = rig
    quest.emulator.wakefulness = "Asleep"
    quest._runner = _StaysAsleep(quest._runner, quest)
    result = prep.prepare()
    assert result.ready is False
    assert result.failed_setting == "awake"
    assert result.message == "headset not prepared: awake"
    assert result.readback["awake"] is False
    assert json.loads(marker.read_text())["status"] == "applying"


def test_prepare_wakefulness_comes_from_power_status_not_the_dumpsys_read(rig, monkeypatch):
    import vr.quest_preparation as qp
    monkeypatch.setattr(qp, "WAKE_READBACK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(qp, "WAKE_POLL_INTERVAL_S", 0.01)
    quest, prep, _ = rig
    # Emulator is Awake (the dumpsys read says awake) but power_status says Asleep.
    monkeypatch.setattr(quest, "power_status", lambda: {"status": "ok", "wakefulness": "Asleep"})
    result = prep.prepare()
    assert result.ready is False
    assert result.failed_setting == "awake"
    assert result.readback["awake"] is False


def test_prepare_power_status_awake_is_enough_even_if_the_dumpsys_read_is_stale(rig, monkeypatch):
    quest, prep, _ = rig
    quest.emulator.wakefulness = "Asleep"
    monkeypatch.setattr(quest, "wake", lambda: {"status": "ok"})  # emulator stays Asleep for _read
    monkeypatch.setattr(quest, "power_status", lambda: {"status": "ok", "wakefulness": "Awake"})
    result = prep.prepare()
    assert result.readback["awake"] is True


def test_prepare_with_no_headset_is_not_ready(tmp_path):
    quest = QuestService(_NoDeviceRunner())  # emulator off, nothing bound
    prep = QuestPreparation(quest, marker_path=tmp_path / "m.json")
    result = prep.prepare()
    assert result.ready is False
    assert result.message.startswith("headset not prepared:")
    assert not (tmp_path / "m.json").exists()


# --- restore ------------------------------------------------------------------

def test_restore_writes_declared_normal_values_not_what_was_found(rig):
    quest, prep, marker = rig
    prep.prepare()
    result = prep.restore("disconnect")
    assert result.ok is True
    assert _normal(quest) == (0, 0, False, 15000)  # found 60000 / 3 are NOT written back
    assert not marker.exists()
    assert result.reason == "disconnect"
    assert result.found["screen_off_timeout_ms"] == 60000  # the record keeps what was found


@pytest.mark.parametrize("reason", ["campaign_end", "stop", "failure", "shutdown", "disconnect"])
def test_restore_on_every_exit_path(rig, reason):
    quest, prep, marker = rig
    prep.prepare()
    result = prep.restore(reason)
    assert result.ok is True and result.reason == reason
    assert _normal(quest) == (0, 0, False, 15000)
    assert not marker.exists()


def test_restore_is_idempotent(rig):
    quest, prep, marker = rig
    prep.prepare()
    first = prep.restore("stop")
    second = prep.restore("stop")
    assert first.ok and second.ok
    assert _normal(quest) == (0, 0, False, 15000)
    assert not marker.exists()


def test_restore_readback_mismatch_keeps_marker_and_names_setting(rig):
    quest, prep, marker = rig
    prep.prepare()
    quest.emulator.inject_readback_fault("guardian_pause")
    result = prep.restore("disconnect")
    assert result.ok is False
    assert result.failed_setting == "guardian_pause"
    assert result.message == "headset not restored: guardian_pause"
    assert marker.exists()  # a later connect retries


def test_restore_if_prepared_is_a_noop_when_never_prepared(rig):
    quest, prep, marker = rig
    before = _normal(quest)
    result = prep.restore_if_prepared("shutdown")
    assert result.skipped is True and result.ok is True
    assert _normal(quest) == before


def test_restore_if_prepared_restores_when_marker_present(rig):
    quest, prep, marker = rig
    prep.prepare()
    result = prep.restore_if_prepared("shutdown")
    assert result.ok and not result.skipped
    assert _normal(quest) == (0, 0, False, 15000)


# --- leftover preparation -----------------------------------------------------

def test_leftover_marker_is_restored_first_at_next_connect(rig):
    quest, prep, marker = rig
    prep.prepare()
    # Server died: a new service object finds the marker and the still-prepared headset.
    fresh = QuestPreparation(quest, marker_path=marker)
    restored_log = []
    original = fresh.restore
    fresh.restore = lambda reason: restored_log.append(reason) or original(reason)
    result = fresh.prepare()
    assert restored_log == ["leftover"]
    assert result.ready is True
    assert result.restored_leftover is not None and result.restored_leftover["ok"] is True
    # The found values of the NEW preparation are the restored (normal) ones,
    # so a leftover is never recorded as the thing to go back to.
    assert result.found["stay_on_while_plugged_in"] == 0
    assert result.found["guardian_pause"] == 0


def test_leftover_that_cannot_be_restored_is_not_ready(rig):
    quest, prep, marker = rig
    prep.prepare()
    quest.emulator.inject_readback_fault("guardian_pause")
    result = QuestPreparation(quest, marker_path=marker).prepare()
    assert result.ready is False
    assert result.message == "headset not prepared: guardian_pause"


# --- verify -------------------------------------------------------------------

def test_verify_passes_when_prepared_and_changes_nothing(rig):
    quest, prep, marker = rig
    prep.prepare()
    quest.emulator.screen_off_timeout_ms = 12345
    marker_before = marker.read_text()
    result = prep.verify()
    assert result.ready is True
    assert quest.emulator.screen_off_timeout_ms == 12345
    assert marker.read_text() == marker_before


def test_verify_refuses_unprepared_headset(rig):
    quest, prep, marker = rig
    result = prep.verify()
    assert result.ready is False
    assert result.message == (
        "headset not prepared: it has not been prepared since connecting; "
        "press Connect headset (or select Real in the side panel)"
    )
    # verify never applies
    assert quest.emulator.guardian_pause is None and not marker.exists()


def test_verify_refuses_when_live_guardian_pause_lost(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.guardian_pause = 0  # e.g. headset rebooted
    result = prep.verify()
    assert result.ready is False
    assert result.failed_setting == "guardian_pause"
    assert result.message == "headset not prepared: guardian_pause"
    assert quest.emulator.guardian_pause == 0  # not re-applied


def test_verify_refuses_when_proximity_override_lost(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.proximity_override = False
    result = prep.verify()
    assert result.failed_setting == "proximity_override"


def test_verify_refuses_when_headset_asleep(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.wakefulness = "Asleep"
    result = prep.verify()
    assert result.failed_setting == "awake"


def test_verify_reports_the_tracking_message_wording_exactly(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.guardian_pause = 0
    quest.emulator.tracking_lost = True  # dialog up because Guardian is no longer paused
    result = prep.verify()
    assert result.ready is False
    expected = (
        "The headset is showing its tracking message. Disconnect and reconnect the headset "
        "(this re-applies the preparation)"
    )
    assert TRACKING_MESSAGE_REASON == expected
    assert result.message == expected
    assert "a-scene" not in result.message


def test_no_dialog_while_guardian_paused_even_if_tracking_lost(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.tracking_lost = True
    assert prep.verify().ready is True


# --- record block -------------------------------------------------------------

def test_record_block_carries_live_values_and_found(rig):
    quest, prep, _ = rig
    prep.prepare()
    block = prep.record_block()
    assert block["prepared"] is True
    assert block["guardian_pause"] == 1
    assert block["stay_on_while_plugged_in"] == 15
    assert block["proximity_override"] is True
    assert block["proximity_state"] == "CLOSE"
    assert block["screen_off_timeout_ms"] == 60000
    assert block["orientation_only_mode"] is False
    assert block["is_tracking_lost"] is False
    assert block["found"]["stay_on_while_plugged_in"] == 3
    assert block["marker_time"]


def test_record_block_never_raises_without_a_headset(tmp_path):
    prep = QuestPreparation(QuestService(_NoDeviceRunner()), marker_path=tmp_path / "m.json")
    block = prep.record_block()
    assert block["prepared"] is False and block["error"]


# --- the headset check only verifies ------------------------------------------

def test_headset_check_entry_verifies_and_never_restores_or_applies(rig):
    from vr.immersive_check import prepare_headset_for_entry

    quest, prep, marker = rig
    prep.prepare()
    quest.preparation = prep
    calls = []
    prep.restore = lambda *a, **k: calls.append("restore")
    prep.prepare = lambda *a, **k: calls.append("prepare")
    steps = []
    blocked = prepare_headset_for_entry(quest, lambda n, r, d, t0: steps.append((n, r)))
    assert calls == []
    assert blocked is None
    assert steps[0] == ("headset_prepared", "ok")
    assert marker.exists()


def test_headset_check_entry_blocks_with_plain_reason_when_unprepared(rig):
    from vr.immersive_check import prepare_headset_for_entry

    quest, prep, _ = rig
    quest.preparation = prep
    steps = []
    blocked = prepare_headset_for_entry(quest, lambda n, r, d, t0: steps.append((n, r)))
    assert blocked is not None
    assert blocked[1].startswith("headset not prepared:")
    assert quest.emulator.guardian_pause is None  # nothing applied by the check


# --- review fix-forward: marker status, identity, dump, lock, record ----------

def test_marker_status_applying_then_prepared(rig):
    quest, prep, marker = rig
    seen = []
    original = quest._runner.run

    # Observe the marker at the first headset write (stay_on put).
    class _Spy:
        def __init__(self, inner):
            self.inner = inner

        def run(self, args):
            if "put" in args and "stay_on_while_plugged_in" in args and marker.exists():
                seen.append(json.loads(marker.read_text())["status"])
            return self.inner.run(args)

    quest._runner = _Spy(quest._runner)
    assert prep.prepare().ok
    assert seen == ["applying"]
    assert json.loads(marker.read_text())["status"] == "prepared"
    assert prep.is_connected() is True


def test_failed_prepare_on_stay_on_readback_cannot_verify(rig):
    quest, prep, marker = rig
    quest.emulator.inject_readback_fault("stay_on_while_plugged_in")
    assert prep.prepare().ok is False
    assert json.loads(marker.read_text())["status"] == "applying"
    assert prep.is_connected() is False
    result = prep.verify()
    assert result.ok is False
    assert result.failed_setting == "not_prepared"


def test_verify_checks_stay_on(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.stay_on_while_plugged_in = 0
    assert prep.verify().failed_setting == "stay_on_while_plugged_in"


def test_old_marker_without_status_is_applying_and_restorable(rig):
    quest, prep, marker = rig
    prep.prepare()
    body = json.loads(marker.read_text())
    del body["status"]
    marker.write_text(json.dumps(body))
    assert prep.is_prepared() is True
    assert prep.is_connected() is False
    assert prep.verify().ok is False
    assert prep.restore("shutdown").ok is True
    assert not marker.exists()


def test_leftover_after_failed_restore_cannot_pass_verify(rig):
    quest, prep, marker = rig
    prep.prepare()
    quest.emulator.inject_readback_fault("guardian_pause")
    assert prep.restore("shutdown").ok is False
    assert marker.exists()
    assert prep.verify().ok is False and prep.is_connected() is False


class _DumpFailsRunner:
    def __init__(self, inner):
        self.inner = inner

    def run(self, args):
        import subprocess

        if "uiautomator" in args:
            raise subprocess.CalledProcessError(1, args, output="", stderr="dump failed")
        return self.inner.run(args)


def test_unreadable_dialog_dump_is_named_and_does_not_block_verify(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest._runner = _DumpFailsRunner(quest._runner)
    assert prep.verify().ok is True
    block = prep.record_block()
    assert block["dialog_visible"] is None
    assert block["dialog_result"] == "tracking_dialog_unreadable"
    assert block["error"] is None
    assert block["guardian_pause"] == 1


def test_dump_removes_stale_window_xml_first(rig):
    quest, prep, _ = rig
    prep.prepare()
    cmds = []
    inner = quest._runner

    class _Spy:
        def run(self, args):
            cmds.append(" ".join(args))
            return inner.run(args)

    quest._runner = _Spy()
    prep.dialog_visible()
    rm = next(i for i, c in enumerate(cmds) if "rm -f /sdcard/window.xml" in c)
    dump = next(i for i, c in enumerate(cmds) if "uiautomator dump" in c)
    assert rm < dump


def test_record_block_one_failed_subread_keeps_the_others(rig):
    quest, prep, _ = rig
    prep.prepare()
    prep._read_orientation_only = lambda serial: (_ for _ in ()).throw(RuntimeError("boom"))
    block = prep.record_block()
    assert block["orientation_only_mode"] is None
    assert block["guardian_pause"] == 1
    assert block["is_tracking_lost"] is False
    assert "orientation_only_mode" in block["error"]


def test_restore_refuses_a_different_headset(rig):
    quest, prep, marker = rig
    prep.prepare()
    body = json.loads(marker.read_text())
    body["serial"] = "OTHER-SERIAL"
    marker.write_text(json.dumps(body))
    result = prep.restore("disconnect")
    assert result.ok is False
    assert result.message == "headset not restored: a different headset/source was prepared"
    assert marker.exists()
    assert quest.emulator.guardian_pause == 1  # nothing written to the wrong headset

    body["serial"] = quest._authorized_device()["serial"]
    body["emulated"] = False
    marker.write_text(json.dumps(body))
    assert prep.restore("disconnect").ok is False


def test_prepare_restore_verify_are_serialised(rig):
    import threading

    quest, prep, _ = rig
    active = []
    overlap = []
    orig = prep._read

    def slow_read(serial):
        active.append(1)
        if len(active) > 1:
            overlap.append(True)
        import time
        time.sleep(0.01)
        try:
            return orig(serial)
        finally:
            active.pop()

    prep._read = slow_read
    prep.prepare()
    threads = [threading.Thread(target=f) for f in (prep.verify, prep.verify, lambda: prep.restore("stop"))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert overlap == []


# --- item 8: firmware identity in the record block (no gate) -------------------

def test_record_block_carries_build_fingerprint_and_package_versions(rig):
    quest, prep, _ = rig
    prep.prepare()
    block = prep.record_block()
    e = quest.emulator
    assert block["build_fingerprint"] == e.build_fingerprint
    assert block["package_versions"] == {
        "systemux": e.package_versions["com.oculus.systemux"],
        "vrshell": e.package_versions["com.oculus.vrshell"],
        "guardian": e.package_versions["com.oculus.guardian"],
    }
    assert all(block["package_versions"].values())


def test_firmware_identity_is_read_only_and_does_not_gate(rig):
    quest, prep, _ = rig
    prep.prepare()
    quest.emulator.build_fingerprint = "oculus/other/os:99"
    quest.emulator.package_versions = {}
    # Unreadable versions are recorded as None; verify() (the gate) is unaffected.
    block = prep.record_block()
    assert block["build_fingerprint"] == "oculus/other/os:99"
    assert block["package_versions"] == {"systemux": None, "vrshell": None, "guardian": None}
    assert prep.verify().ready is True
    assert not block["error"]


def test_firmware_subread_failure_keeps_the_other_fields(rig):
    quest, prep, _ = rig
    prep.prepare()
    prep._read_build_fingerprint = lambda serial: (_ for _ in ()).throw(RuntimeError("boom"))
    block = prep.record_block()
    assert block["build_fingerprint"] is None
    assert block["package_versions"]["vrshell"]
    assert block["guardian_pause"] == 1
    assert "build_fingerprint" in block["error"]


def test_firmware_reads_send_no_state_changing_command(rig):
    quest, prep, _ = rig
    serial = prep._serial()
    seen = []
    inner = quest._runner.run
    quest._runner.run = lambda args: (seen.append(" ".join(map(str, args))), inner(args))[1]
    prep._read_build_fingerprint(serial)
    prep._read_package_versions(serial)
    assert seen and all(("getprop ro.build.fingerprint" in c) or ("dumpsys package" in c) for c in seen)


# --- T-142: debug.oculus.refreshRate is released at prepare and restore -------

def test_prepare_releases_a_lingering_refresh_property_and_records_what_was_found(rig):
    quest, prep, marker = rig
    quest._runner.run(["adb", "shell", "setprop", "debug.oculus.refreshRate", "90"])
    assert quest.emulator.refresh_property_hz == 90
    result = prep.prepare()
    assert result.ready is True
    assert quest.emulator.refresh_property_hz == 0
    assert json.loads(marker.read_text())["found"]["refresh_rate_property"] == 90
    assert result.found["refresh_rate_property"] == 90
    assert prep.record_block()["refresh_rate_property"] == 0


def test_restore_writes_the_declared_normal_value_not_the_recorded_one(rig):
    quest, prep, _ = rig
    quest._runner.run(["adb", "shell", "setprop", "debug.oculus.refreshRate", "90"])
    assert prep.prepare().ready is True
    # A Run sets the property per block; nothing else restores it.
    quest._runner.run(["adb", "shell", "setprop", "debug.oculus.refreshRate", "72"])
    result = prep.restore("test")
    assert result.ready is True
    assert quest.emulator.refresh_property_hz == 0  # NOT the recorded 90


def test_verify_does_not_require_the_refresh_property_to_be_zero(rig):
    quest, prep, _ = rig
    assert prep.prepare().ready is True
    quest._runner.run(["adb", "shell", "setprop", "debug.oculus.refreshRate", "72"])
    assert prep.verify().ready is True
