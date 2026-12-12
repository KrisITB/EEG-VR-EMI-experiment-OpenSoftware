"""Production recovery steps behind the automatic campaign retry (fakes only, no hardware)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from eeg import campaign_auto_retry as car
from eeg.campaign_auto_recovery import LiveRecoveryActions, is_contact_verdict_failure

pytestmark = pytest.mark.tier1


class Board:
    def __init__(self, recover_ok=True, emulator=False):
        self.recover_ok = recover_ok
        self.is_emulator = emulator
        self.is_streaming = True
        self.stream_loss_detected = True
        self._impedance_running = False
        self.recovered = 0

    async def recover_normal_configuration(self):
        self.recovered += 1
        if not self.recover_ok:
            raise RuntimeError("Real Cyton+Daisy must be connected for configuration recovery")
        return {"status": "recovered"}


class State:
    def __init__(self, board, quest=None):
        self.board = board
        self.quest = quest
        self.modes: list[str] = []

    async def request_device_mode(self, device, mode, *, selected_by=None):
        assert device == "eeg"
        self.modes.append(mode)
        if mode != "off":
            self.board.stream_loss_detected = False
            self.board.is_streaming = True
        return {}


class Routes:
    """Fake in-process routes: the sitting check runs for two polls; Arm answers as planned."""

    def __init__(self, board, arm=(200, {"campaign_resume": {"resumed": True}})):
        self.board = board
        self.arm = arm
        self.calls: list[tuple] = []
        self.sitting_status = 200
        self.restart = (200, {"armed": False})

    async def __call__(self, method, path, *, params=None, json=None):
        self.calls.append((method, path, params, json))
        if path == "/api/arm/restart":
            return self.restart
        if path == "/api/impedance":
            if self.sitting_status == 200:
                self.board._impedance_running = True
                self.board._polls_left = 2
            return self.sitting_status, {"status": "started"} if self.sitting_status == 200 else {"error": "Board not streaming"}
        if path == "/api/arm":
            return self.arm
        raise AssertionError(path)


def _actions(board, routes, quest=None, headset_ok=True):
    state = State(board, quest=quest)
    headset_calls = []

    async def sleep(_s):
        board._polls_left -= 1
        if board._polls_left <= 0:
            board._impedance_running = False

    async def headset_connect(_state):
        headset_calls.append(True)
        return {"prepared": headset_ok, "message": "headset asleep"}

    actions = LiveRecoveryActions(state, board, routes, sleep=sleep, headset_connect=headset_connect)
    return actions, state, headset_calls


def _run(actions, cause, should_continue=lambda: True, campaign=None):
    return asyncio.run(actions.recover(cause=cause, campaign=campaign or {}, should_continue=should_continue))


def _paths(routes):
    return [(c[1], (c[2] or {}).get("phase"), (c[3] or {}).get("purpose")) for c in routes.calls]


def test_stream_loss_toggles_eeg_runs_a_sitting_check_and_rearms():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS)
    assert result["resumed"] is True
    assert state.modes == ["off", "real"]  # the toggle, not a bare "real"
    assert board.recovered == 0
    assert _paths(routes) == [("/api/impedance", "sitting", None), ("/api/arm", None, "hardware_system_test")]
    assert [s["step"] for s in result["steps"]] == ["reconnect_eeg", "prepare_headset", "sitting_check", "rearm"]


def test_emulator_reconnect_returns_to_the_emulator():
    board = Board(emulator=True)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    assert _run(actions, car.STREAM_LOSS)["resumed"] is True
    assert state.modes == ["off", "emulator"]


@pytest.mark.parametrize("cause", list(car.BOARD_RECOVERY_CAUSES))
def test_board_causes_recover_the_configuration_without_a_reconnect_or_sitting_check(cause):
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, cause)
    assert result["resumed"] is True
    assert board.recovered == 1 and state.modes == []
    assert _paths(routes) == [("/api/arm", None, "hardware_system_test")]


def test_a_failed_configuration_recovery_falls_back_to_a_reconnect_and_sitting_check():
    board = Board(recover_ok=False)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.RADIO_LOCK)
    assert result["resumed"] is True
    assert state.modes == ["off", "real"]
    assert [s["step"] for s in result["steps"]] == [
        "recover_board", "reconnect_eeg", "prepare_headset", "sitting_check", "rearm"]


@pytest.mark.parametrize("cause", [car.HEADSET_NOT_PREPARED, car.IMMERSIVE_ENTRY_UNCONFIRMED])
def test_headset_causes_wake_and_prepare_the_headset_then_rearm(cause):
    board = Board()
    routes = Routes(board)
    actions, state, headset_calls = _actions(board, routes, quest=object())
    result = _run(actions, cause)
    assert result["resumed"] is True
    assert headset_calls == [True]
    assert state.modes == [] and board.recovered == 0
    assert _paths(routes) == [("/api/arm", None, "hardware_system_test")]


def test_a_headset_that_cannot_be_prepared_is_a_failed_retry_without_an_arm():
    board = Board()
    routes = Routes(board)
    actions, _state, _ = _actions(board, routes, quest=object(), headset_ok=False)
    result = _run(actions, car.HEADSET_NOT_PREPARED)
    assert result["resumed"] is False and not result.get("needs_human")
    assert routes.calls == []


def test_an_arm_contact_step_naming_channels_is_a_contact_qc_failure():
    board = Board()
    arm_body = {"state": "disarmed", "attempts": [{"attempt": 1, "passed": False, "steps": [
        {"name": "connections", "passed": True, "message": "ok"},
        {"name": "impedance", "passed": False,
         "message": "Contact check failed: CH05 is 640.0 kOhm, above the 500.0 kOhm limit"},
    ]}]}
    routes = Routes(board, arm=(200, arm_body))
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS)
    assert result["resumed"] is False and result["contact_qc_failure"] is True
    assert result["steps"][-1]["status"] == "contact_failed"


def test_an_arm_liveness_failure_is_an_ordinary_failed_retry():
    board = Board()
    arm_body = {"state": "disarmed", "attempts": [{"attempt": 1, "passed": False, "steps": [
        {"name": "device_liveness", "passed": False, "message": "Board configuration not yet confirmed"},
    ]}]}
    routes = Routes(board, arm=(200, arm_body))
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.BOARD_CONFIGURATION_UNCONFIRMED)
    assert result["resumed"] is False
    assert not result.get("contact_qc_failure") and not result.get("needs_human")


@pytest.mark.parametrize("arm, needs_human", [
    ((409, {"error": "Readiness checks have failed on all 3 attempts. A reset is required before Arm may be pressed again."}), True),
    ((409, {"error": "The software has changed since this campaign started", "reason_code": "rearm_resume_refused"}), True),
    ((200, {"campaign_resume": {"resumed": False, "reason_code": "placement_confirmation_required"}}), True),
    ((409, {"error": "Arm is already in progress -- wait for it to finish."}), False),
])
def test_arm_refusals_that_waiting_cannot_fix_need_a_person(arm, needs_human):
    board = Board()
    routes = Routes(board, arm=arm)
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.SD_CLOSE_ACK_MISSING)
    assert result["resumed"] is False
    assert bool(result.get("needs_human")) is needs_human


def test_an_operator_stop_between_steps_never_reaches_the_arm():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    flags = iter([True])  # allowed at the start, stopped right after the reconnect
    result = _run(actions, car.STREAM_LOSS, should_continue=lambda: next(flags, False))
    assert result["resumed"] is False
    assert state.modes == ["off", "real"]
    assert routes.calls == []


# OLD -> SUCCESSOR (D-92 amended, human researcher 2026-11-17, relayed by the PM: "it should be
# only information not blocking anything. pre-run test will validate contacts"). Old:
# test_a_refused_sitting_check_is_a_failed_retry_without_an_arm. Successor: the refusal is
# recorded as information only (blocking False) and the full Arm still runs and resumes.
def test_a_refused_sitting_check_is_recorded_as_information_and_the_arm_still_runs():
    board = Board()
    routes = Routes(board)
    routes.sitting_status = 409
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS)
    assert result["resumed"] is True, result
    assert _paths(routes) == [("/api/impedance", "sitting", None), ("/api/arm", None, "hardware_system_test")]
    (sitting,) = [s for s in result["steps"] if s["step"] == "sitting_check"]
    assert sitting["status"] == "refused" and sitting["blocking"] is False
    assert sitting["note"] == car.SITTING_CHECK_INFORMATION_ONLY_TEXT


def test_a_completed_sitting_check_is_recorded_as_information_only():
    board = Board()
    routes = Routes(board)
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS)
    (sitting,) = [s for s in result["steps"] if s["step"] == "sitting_check"]
    assert sitting["status"] == "done" and sitting["blocking"] is False
    assert sitting["note"] == car.SITTING_CHECK_INFORMATION_ONLY_TEXT


def test_a_passing_arm_step_is_never_read_as_a_contact_failure():
    """D-92 amended (2026-11-17): Arm step 3 passes a sitting check naming CH05 as
    information only; its strict verdict is kept in the detail and must not stop a retry."""

    step = {"name": "impedance", "passed": True, "message": "information only",
            "detail": {"contact_status": "not_required_at_arm", "failed_channels": ["CH05"],
                       "advisory_verdict": {"contact_status": "out_of_policy"}}}
    assert is_contact_verdict_failure(step) is False


# ------------------------------------------------------------ production wiring
def test_the_live_campaign_is_wired_with_the_six_retry_schedule_through_the_apps_own_routes():
    import main
    from eeg.campaign_auto_recovery import asgi_request

    orch = main.state.campaign_rearm.orchestrator()
    policy = orch._auto_retry
    assert isinstance(policy, car.AutoRetryPolicy)
    assert policy.waits_s == (60.0, 120.0, 120.0, 180.0, 180.0, 180.0) + (600.0,) * 6  # D-113 (g)
    assert isinstance(policy.actions, LiveRecoveryActions)
    # The in-process route client reaches the real app (read-only route here).
    status, body = asyncio.run(asgi_request(main.app)("GET", "/api/campaign/status"))
    assert status == 200 and "state" in body


# ------------------------------------------ review fix-forward (eeg-review F2/F3/F4)
def test_f2_the_sitting_check_poll_stops_as_soon_as_the_operator_stops_the_retry():
    board = Board()
    routes = Routes(board)
    state = State(board)
    polls = []

    async def sleep(_s):
        polls.append(_s)  # the scan never finishes on its own

    actions = LiveRecoveryActions(state, board, routes, sleep=sleep)
    flags = iter([True, True, True, True, False])  # stop during the scan
    result = _run(actions, car.STREAM_LOSS, should_continue=lambda: next(flags, False))
    assert result["resumed"] is False and result["reason"] == "cancelled by the operator"
    assert len(polls) <= 1
    assert _paths(routes) == [("/api/impedance", "sitting", None)]  # never the Arm


@pytest.mark.parametrize("cause", [car.RADIO_LOCK, car.STREAM_LOSS, car.HEADSET_NOT_PREPARED])
def test_f3_a_running_contact_check_blocks_the_retry_before_anything_is_touched(cause):
    board = Board()
    board._impedance_running = True  # the operator's own scan
    routes = Routes(board)
    actions, state, headset_calls = _actions(board, routes, quest=object())
    result = _run(actions, cause)
    assert result["resumed"] is False and result["operator_active"] is True
    assert board.recovered == 0 and state.modes == [] and headset_calls == [] and routes.calls == []


def test_f3_a_scan_started_after_a_failed_board_recovery_never_gets_a_reconnect_underneath():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)

    async def recover_then_operator_scans():
        board._impedance_running = True
        raise RuntimeError("Wait for the active impedance transaction to finish.")

    board.recover_normal_configuration = recover_then_operator_scans
    result = _run(actions, car.SD_CLOSE_ACK_MISSING)
    assert result["operator_active"] is True
    assert state.modes == []  # no EEG Off under the operator's scan
    assert routes.calls == []


def test_f3_an_arm_in_progress_blocks_the_retry():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    state.arm_in_progress = lambda: True
    result = _run(actions, car.BOARD_CONFIGURATION_UNCONFIRMED)
    assert result["operator_active"] is True and board.recovered == 0 and routes.calls == []


def test_f3_an_operator_eeg_mode_change_during_recovery_withdraws_the_retry():
    board = Board()
    routes = Routes(board)
    state = State(board, quest=object())
    state.eeg_device = SimpleNamespace(state=SimpleNamespace(selection_revision=4))
    original = state.request_device_mode

    async def request_device_mode(device, mode, *, selected_by=None):
        state.eeg_device.state.selection_revision += 1
        return await original(device, mode, selected_by=selected_by)

    state.request_device_mode = request_device_mode

    async def operator_toggles_during_headset(_state):
        state.eeg_device.state.selection_revision += 1  # someone else changed the EEG mode
        return {"prepared": True}

    actions = LiveRecoveryActions(state, board, routes, headset_connect=operator_toggles_during_headset)
    result = _run(actions, car.STREAM_LOSS)
    assert result["operator_active"] is True and "EEG mode" in result["reason"]
    assert routes.calls == []  # no sitting check, no Arm


@pytest.mark.parametrize("step, contact", [
    ({"name": "impedance", "passed": False,
      "message": "The contact record fails the frozen phantom contact policy (500 kOhm absolute): within-scan ratio.",
      "detail": {"contact_status": "out_of_policy", "failed_channels": []}}, True),
    ({"name": "impedance", "passed": False, "message": "No contact record for this connection.",
      "detail": {"contact_status": "out_of_policy", "failures": [{"text": "ratio"}]}}, True),
    ({"name": "impedance", "passed": False, "message": "Something unexpected.", "detail": {}}, True),
    ({"name": "impedance", "passed": False, "message": "No contact record yet.",
      "detail": {"contact_status": "no_record"}}, False),
    ({"name": "impedance", "passed": False, "message": "Board unavailable.",
      "detail": {"contact_status": "board_unavailable"}}, False),
    ({"name": "eeg_preflight", "passed": False, "message": "contact sub-check failed",
      "detail": {"checks": {"contact_qualification": {"detail": {"contact_status": "out_of_policy"}}}}}, True),
    ({"name": "eeg_preflight", "passed": False, "message": "marker latency too high", "detail": {}}, False),
    ({"name": "device_liveness", "passed": False, "message": "Board configuration not yet confirmed"}, False),
])
def test_f4_a_contact_step_that_reached_a_verdict_stops_the_retries(step, contact):
    assert is_contact_verdict_failure(step) is contact


# ------------------------------------------------------------------- D-90
# D-90 (human researcher, 2026-11-02): Main campaigns use the same automatic retry; the
# long-pause Arm refusal ("Cyton pre-command mode query did not prove default mode") is a
# retried cause whose recovery is what cleared it by hand: Arm Restart, then the board
# configuration recovery (POST /api/board/configuration/recover's logic), then the Arm.
LONG_PAUSE_PREFLIGHT_STEP = {
    "name": "eeg_preflight", "passed": False,
    "message": "Hardware marker/AUX check failed: Cyton pre-command mode query did not prove "
               "default mode -- marker never observed. Board left in unknown mode; stream stopped.",
    "detail": {"sub_checks": [
        {"name": "board_streaming", "passed": True, "detail": {}},
        {"name": "contact_qualification", "passed": True, "detail": {"contact_status": "qualified"}},
        {"name": "marker_aux_path", "passed": False, "detail": {"marker_aux_status": "hardware_failed"}},
    ]},
}


def test_d90_mode_unproven_restarts_the_arm_recovers_the_configuration_then_rearms():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "hardware_system_test"})
    assert result["resumed"] is True
    assert board.recovered == 1 and state.modes == []
    assert _paths(routes) == [("/api/arm/restart", None, None), ("/api/arm", None, "hardware_system_test")]
    assert routes.calls[0][3] == {"ack_warning": True}
    assert [s["step"] for s in result["steps"]] == ["restart_arm", "recover_board", "prepare_headset", "rearm"]


def test_d90_mode_unproven_with_a_failed_configuration_recovery_reconnects_and_checks_contact():
    board = Board(recover_ok=False)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "hardware_system_test"})
    assert result["resumed"] is True
    assert state.modes == ["off", "real"]
    assert [s["step"] for s in result["steps"]] == [
        "restart_arm", "recover_board", "reconnect_eeg", "prepare_headset", "sitting_check", "rearm"]
    assert _paths(routes)[-1] == ("/api/arm", None, "hardware_system_test")


class Budget:
    def __init__(self, used=3):
        self.attempts_used = used
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.attempts_used = 0


class PairMachine:
    """The pair-state fields an Arm Restart would reset (eeg.pair_state_machine.restart)."""

    def __init__(self, state="paused", paused_from=None, precheck_attempts=0, pair_retry_used=False):
        from eeg.pair_state_machine import PairState
        self.state = PairState(state)
        self._paused_from = PairState(paused_from) if paused_from else None
        self.precheck_attempts = precheck_attempts
        self.pair_retry_used = pair_retry_used
        self.restarts = 0

    def restart(self):
        self.restarts += 1


def _with_pair(actions, state, machine, budget=None):
    state.protocols = SimpleNamespace(pair_state_machine=machine,
                                      restart_pair_state=lambda: setattr(machine, "restarts", machine.restarts + 1))
    state.arm_attempt_budget = budget or Budget()
    return actions


def test_main_mode_unproven_never_calls_the_arm_restart_and_keeps_the_pair_state():
    """F1: for Main the safe equivalent of the Arm Restart only refills the 3-press Arm
    budget -- no /api/arm/restart, so the pair state (immediate pair retry, pre-check
    count), the frozen manifest and the slot are untouched; then the same Main re-arm."""

    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    machine = PairMachine("paused", paused_from="immediate_pair_retry", precheck_attempts=2, pair_retry_used=True)
    budget = Budget(used=3)
    _with_pair(actions, state, machine, budget)
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "main"})
    assert result["resumed"] is True
    assert all(c[1] != "/api/arm/restart" for c in routes.calls)
    assert _paths(routes) == [("/api/arm", None, "main")]
    assert [s["step"] for s in result["steps"]] == ["reset_arm_budget", "recover_board", "prepare_headset", "rearm"]
    assert budget.resets == 1
    assert machine.restarts == 0
    assert (machine.precheck_attempts, machine.pair_retry_used) == (2, True)


@pytest.mark.parametrize("paused_from, precheck, retry_used", [
    ("pre_check", 0, False), ("pre_check", 2, False), ("immediate_pair_retry", 1, True),
])
def test_f1_hst_never_restarts_the_arm_when_it_would_reset_pair_counters(paused_from, precheck, retry_used):
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    _with_pair(actions, state, PairMachine("paused", paused_from, precheck, retry_used))
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "hardware_system_test"})
    assert result["resumed"] is False and result["needs_human"] is True
    assert "pair" in result["reason"]
    assert routes.calls == [] and board.recovered == 0


@pytest.mark.parametrize("machine", [
    PairMachine("run_collection"),
    # paused mid-Run / stopped: Continue itself restarts the pair at a fresh Pre-check
    PairMachine("paused", "run_collection", precheck_attempts=2, pair_retry_used=True),
    PairMachine("stopped", None, precheck_attempts=3, pair_retry_used=True),
])
def test_f1_hst_restarts_the_arm_when_continue_would_reset_the_same_counters(machine):
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    _with_pair(actions, state, machine)
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "hardware_system_test"})
    assert result["resumed"] is True
    assert _paths(routes)[0] == ("/api/arm/restart", None, None)


def test_f1_an_unreadable_pair_state_never_restarts_the_arm():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    state.protocols = SimpleNamespace()  # no pair_state_machine: fail closed
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "hardware_system_test"})
    assert result["needs_human"] is True and routes.calls == []


@pytest.mark.parametrize("cause", [car.STREAM_LOSS, car.RADIO_LOCK])
def test_main_a_recovery_that_needs_a_reconnect_runs_the_sitting_check_then_rearms_as_main(cause):
    """D-92 (replaces the pre-D-92 "a Main reconnect stops for a person" assertion): Main
    may continue across a reconnect -- the EEG mode is toggled, the between-sittings
    contact check runs (bound to the paused Main collection), then the Arm re-arms as Main."""

    board = Board(recover_ok=False)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, cause, campaign={"purpose": "main"})
    assert result["resumed"] is True and not result.get("needs_human")
    assert state.modes == ["off", "real"]
    assert _paths(routes)[-2:] == [("/api/impedance", "sitting", None), ("/api/arm", None, "main")]


@pytest.mark.parametrize("path", ["/api/arm/restart", "/api/arm"])
def test_f5_an_arm_lock_409_is_operator_activity_not_a_failed_retry(path):
    board = Board()
    routes = Routes(board)
    busy = (409, {"error": "Arm is already in progress -- wait for it to finish."})
    if path == "/api/arm/restart":
        routes.restart = (409, {"error": "Arm is in progress -- wait for it to finish, then press Restart."})
    else:
        routes.arm = busy
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.CYTON_MODE_UNPROVEN if path == "/api/arm/restart" else car.RADIO_LOCK,
                  campaign={"purpose": "hardware_system_test"})
    assert result["resumed"] is False and result.get("operator_active") is True


def test_d90_a_refused_arm_restart_is_a_failed_retry_without_recovery_or_arm():
    board = Board()
    routes = Routes(board)
    routes.restart = (500, {"error": "Internal Server Error"})
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.CYTON_MODE_UNPROVEN)
    assert result["resumed"] is False and not result.get("needs_human")
    assert not result.get("contact_qc_failure")
    assert board.recovered == 0 and _paths(routes) == [("/api/arm/restart", None, None)]


@pytest.mark.parametrize("cause", [car.HEADSET_NOT_PREPARED, *car.BOARD_RECOVERY_CAUSES])
def test_d90_other_causes_never_restart_the_arm_and_rearm_for_main_as_main(cause):
    board = Board()
    routes = Routes(board)
    actions, _state, _ = _actions(board, routes, quest=object())
    result = _run(actions, cause, campaign={"purpose": "main"})
    assert result["resumed"] is True
    assert all(c[1] != "/api/arm/restart" for c in routes.calls)
    assert _paths(routes)[-1] == ("/api/arm", None, "main")


def test_d90_an_unknown_purpose_is_never_recovered():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS, campaign={"purpose": "rehearsal"})
    assert result["resumed"] is False and result["needs_human"] is True
    assert routes.calls == [] and state.modes == [] and board.recovered == 0


def test_d90_the_long_pause_arm_refusal_is_not_a_contact_verdict_and_classifies_as_mode_unproven():
    assert is_contact_verdict_failure(LONG_PAUSE_PREFLIGHT_STEP) is False
    arm_body = {"state": "disarmed", "attempts": [{"attempt": 1, "passed": False, "steps": [
        {"name": "connections", "passed": True, "message": "ok"}, LONG_PAUSE_PREFLIGHT_STEP]}]}
    board = Board()
    routes = Routes(board, arm=(200, arm_body))
    actions, _state, _ = _actions(board, routes)
    result = _run(actions, car.HEADSET_NOT_PREPARED)
    assert result["resumed"] is False and not result.get("contact_qc_failure")
    assert car.classify_retry_cause(None, result["reason"]) == car.CYTON_MODE_UNPROVEN


def test_d90_a_preflight_that_also_failed_contact_still_stops_the_retries():
    step = {**LONG_PAUSE_PREFLIGHT_STEP, "detail": {"sub_checks": [
        {"name": "contact_qualification", "passed": False,
         "detail": {"contact_status": "out_of_policy", "failed_channels": ["CH05"]}},
        {"name": "marker_aux_path", "passed": False, "detail": {"marker_aux_status": "hardware_failed"}},
    ]}}
    assert is_contact_verdict_failure(step) is True


def test_d120_a_deadline_stop_is_recorded_as_the_time_limit_not_the_operator():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    flags = iter([True])

    class DeadlineStop:
        def __call__(self):
            return next(flags, False)

        def stop_reason(self):
            return "time_limit"

    result = _run(actions, car.STREAM_LOSS, should_continue=DeadlineStop())
    assert result["resumed"] is False
    assert {"step": "cancelled", "status": "time_limit"} in result["steps"]
    assert "operator" not in result["reason"].lower()
    assert routes.calls == []
