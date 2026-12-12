"""D-92 (human researcher, written decision): Main may continue across a reconnect.

When a Main campaign pauses and the board is reconnected (a dropout or a battery swap),
the between-sittings contact check of D-86 (``POST /api/impedance?phase=sitting``; the
500 kOhm absolute and 3x within-scan max/median rules, no 2x post/pre) is measured and
recorded, and the SAME Main campaign resumes -- automatically under D-90's retry, or
through the operator's Arm after a person's battery swap. Every Run keeps its own
before-Run and after-Run scans with all three rules. A code change (runtime fingerprint
change) still blocks a Main resume (D-87's carry-over is technical validation only).

D-92 amended (human researcher, 2026-11-17, relayed by the PM): "it should be only
information not blocking anything. pre-run test will validate contacts, and even if they
are above 2x from previous pair it doesn't really matter at this stage imho". The sitting
check is INFORMATION ONLY: it is measured, recorded (``blocking: False``) and shown, but it
never stops a resume or a Run start. The within-Run 2x end-of-Run rule is unchanged
("1 it is then"). A Run's OWN contact check naming channels is still never retried.

Fakes only: no hardware, no live server, no sleeping.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from eeg import campaign_auto_retry as car
from eeg.acquisition.main_collection import MainCollectionController
from eeg.campaign_auto_recovery import is_contact_verdict_failure
from eeg.operational_qc.contact_record import evaluate_contact_record, write_contact_record

from tests.test_campaign_auto_recovery import Board, Routes, _actions, _paths, _run
from tests.test_main_collection_auto_retry import MAIN_CAUSE_OUTCOMES, MainExec, _build
from tests.test_sitting_contact_check import _armed_board, _full, _records, _route_harness, _summary

pytestmark = pytest.mark.tier1

MAIN_ID = "main-collection-0123abcd"


# ------------------------------------------------- automatic retry: the recovery
def test_main_stream_loss_reconnects_runs_the_sitting_check_and_rearms_as_main():
    board = Board()
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS, campaign={"purpose": "main"})
    assert result["resumed"] is True, result
    assert state.modes == ["off", "real"]
    assert [s["step"] for s in result["steps"]] == ["reconnect_eeg", "prepare_headset", "sitting_check", "rearm"]
    assert _paths(routes) == [("/api/impedance", "sitting", None), ("/api/arm", None, "main")]


@pytest.mark.parametrize("cause", [car.RADIO_LOCK, car.IMPEDANCE_NON_EVALUABLE])
def test_main_failed_board_recovery_falls_through_to_reconnect_and_sitting_check(cause):
    board = Board(recover_ok=False)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, cause, campaign={"purpose": "main"})
    assert result["resumed"] is True, result
    assert [s["step"] for s in result["steps"]] == [
        "recover_board", "reconnect_eeg", "prepare_headset", "sitting_check", "rearm"]
    assert _paths(routes)[-2:] == [("/api/impedance", "sitting", None), ("/api/arm", None, "main")]


def test_main_long_pause_refusal_never_restarts_the_arm_even_with_a_reconnect():
    board = Board(recover_ok=False)
    routes = Routes(board)
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.CYTON_MODE_UNPROVEN, campaign={"purpose": "main"})
    assert result["resumed"] is True, result
    assert all(c[1] != "/api/arm/restart" for c in routes.calls)
    assert [s["step"] for s in result["steps"]][-3:] == ["prepare_headset", "sitting_check", "rearm"]


#: What Arm step 3 now returns for a sitting check naming CH05 (``contact_required=False``):
#: passed, the strict verdict kept as information, never blocking.
INFO_ONLY_SITTING_STEP = {
    "name": "impedance", "passed": True,
    "message": "Electrode contact is not required by the pre-run checks: each Run checks its own contact at Run start.",
    "detail": {"contact_status": "not_required_at_arm", "contact_required": False,
               "record_phase": "sitting", "record_campaign_id": MAIN_ID, "blocking": False,
               "advisory_verdict": {"passed": False, "contact_status": "out_of_policy",
                                    "message": "1 channel(s) fail: CH05 640.0 kOhm is over the 500 kOhm absolute limit"}},
}


# OLD -> SUCCESSOR (D-92 amended, human researcher 2026-11-17: "it should be only information
# not blocking anything"). Old: test_main_failing_sitting_check_naming_channels_is_a_contact_failure_never_retried
# (an Arm reply failing on a sitting record naming CH05 stopped the retry as a contact failure).
# Successor: the sitting check naming CH05 is information only; the same Main campaign resumes.
def test_main_sitting_check_naming_channels_is_information_only_and_main_resumes():
    board = Board()
    routes = Routes(board, arm=(200, {"state": "armed", "attempts": [{"steps": [INFO_ONLY_SITTING_STEP]}],
                                      "campaign_resume": {"resumed": True}}))
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS, campaign={"purpose": "main"})
    assert result["resumed"] is True, result
    assert not result.get("contact_qc_failure")
    assert is_contact_verdict_failure(INFO_ONLY_SITTING_STEP) is False
    (sitting,) = [s for s in result["steps"] if s["step"] == "sitting_check"]
    assert sitting["status"] == "done" and sitting["blocking"] is False
    assert sitting["note"] == car.SITTING_CHECK_INFORMATION_ONLY_TEXT


def test_main_a_refused_sitting_check_is_recorded_and_main_still_resumes():
    """D-92 amended (2026-11-17, "only information not blocking anything"): a sitting
    check the route refuses is recorded as information and the full Arm still runs
    (the Arm's own board checks decide; each Run's pre-run contact check judges contact)."""

    board = Board()
    routes = Routes(board)
    routes.sitting_status = 409
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS, campaign={"purpose": "main"})
    assert result["resumed"] is True, result
    assert _paths(routes) == [("/api/impedance", "sitting", None), ("/api/arm", None, "main")]
    (sitting,) = [s for s in result["steps"] if s["step"] == "sitting_check"]
    assert sitting["status"] == "refused" and sitting["blocking"] is False


def test_the_information_only_sentence_uses_operator_terms():
    text = car.SITTING_CHECK_INFORMATION_ONLY_TEXT
    assert "information only" in text and "pre-run checks" in text
    assert "Arm" not in text


def test_main_code_change_refusal_after_a_reconnect_needs_a_person():
    board = Board()
    routes = Routes(board, arm=(409, {"error": "The Main collection was started on different software",
                                      "reason_code": "rearm_resume_refused"}))
    actions, state, _ = _actions(board, routes)
    result = _run(actions, car.STREAM_LOSS, campaign={"purpose": "main"})
    assert result["resumed"] is False and result["needs_human"] is True


# --------------------------------------------- automatic retry: the Main controller
def test_main_stream_loss_is_scheduled_and_resumes_the_same_collection(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        session = controller.status()["controller_session_id"]
        final = await controller.wait()
        return final, session, actions, clock

    final, session, actions, clock = asyncio.run(scenario())
    assert final["state"] == "collection_complete" and final["accepted_count"] == 24
    assert final["controller_session_id"] == session  # the same Main campaign, not a new one
    assert actions.calls == [car.STREAM_LOSS] and set(actions.purposes) == {"main"}
    assert clock.waits == [60.0]


# OLD -> SUCCESSOR (D-92 amended, human researcher 2026-11-17: "it should be only information
# not blocking anything. pre-run test will validate contacts"). Old:
# test_main_contact_failure_from_the_sitting_check_stops_the_retries (a sitting check naming
# channels stopped the Main retries, outcome stopped_contact_qc_failure). Successor: the REAL
# recovery (LiveRecoveryActions on fake routes) runs the sitting check, records it as
# information only, the Arm passes and the SAME Main collection resumes and completes.
def test_main_sitting_check_naming_channels_never_stops_the_retries_and_main_completes(tmp_path):
    from tests.test_main_collection_auto_retry import Clock

    box: dict = {}

    class ResumingRoutes(Routes):
        async def __call__(self, method, path, *, params=None, json=None):
            if path != "/api/arm":
                return await super().__call__(method, path, params=params, json=json)
            self.calls.append((method, path, params, json))
            await box["controller"].continue_full_auto(operator_identity="campaign_auto_retry")
            return 200, {"state": "armed", "attempts": [{"steps": [INFO_ONLY_SITTING_STEP]}],
                         "campaign_resume": {"resumed": True}}

    async def scenario():
        board = Board()
        routes = ResumingRoutes(board)
        actions, _state, _ = _actions(board, routes)
        clock = Clock()
        policy = car.AutoRetryPolicy(actions, sleep=clock.sleep, clock=clock.time, cancel_wait_s=1.0,
                                     retry_time_limit_s=float("inf"), same_failure_stop=False)
        executor = MainExec()
        controller = MainCollectionController(tmp_path, executor, auto_retry=policy)
        box["controller"] = controller
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        session = controller.status()["controller_session_id"]
        final = await controller.wait()
        return final, session, routes

    final, session, routes = asyncio.run(scenario())
    assert final["state"] == "collection_complete" and final["accepted_count"] == 24, final
    assert final["controller_session_id"] == session  # the same Main collection
    (retry,) = final["auto_retries"]
    assert retry["outcome"] == "resumed", retry
    (sitting,) = [s for s in retry["steps"] if s["step"] == "sitting_check"]
    assert sitting["blocking"] is False  # recorded in the retry ledger as information only
    assert _paths(routes) == [("/api/impedance", "sitting", None), ("/api/arm", None, "main")]


def test_main_pause_naming_channels_is_never_scheduled(tmp_path):
    async def scenario():
        controller, executor, actions, clock = _build(tmp_path)
        executor.queues[3] = [{"status": "aborted",
                               "abort_reason": "contact check failed: CH05 above 500 kOhm"}]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), actions

    final, actions = asyncio.run(scenario())
    assert final["state"] == "paused_by_gate" and actions.calls == []


def test_a_main_resume_still_invalidates_the_run_boundary_so_each_run_scans_again(tmp_path):
    class Exec(MainExec):
        def __init__(self):
            super().__init__()
            self.invalidations: list[str] = []

        def invalidate_boundary(self, reason):
            self.invalidations.append(reason)

    async def scenario():
        executor = Exec()
        controller, executor, actions, clock = _build(tmp_path, executor=executor)
        executor.queues[3] = [dict(MAIN_CAUSE_OUTCOMES[car.STREAM_LOSS])]
        await controller.start(mode="full_auto", operator_identity="investigator")
        return await controller.wait(), executor

    final, executor = asyncio.run(scenario())
    assert final["state"] == "collection_complete"
    assert "retry" in executor.invalidations  # the resume never carries a boundary scan over


def test_main_controller_stamps_the_runtime_it_started_on(tmp_path):
    async def scenario():
        controller = MainCollectionController(tmp_path, MainExec(), runtime_fingerprint=lambda: "fp-1")
        await controller.start(mode="full_auto", operator_identity="investigator")
        await controller.wait()
        return controller.status()

    assert asyncio.run(scenario())["runtime_fingerprint"] == "fp-1"


# ---------------------------------------------------- the sitting check for Main
def test_the_sitting_route_accepts_a_paused_main_campaign_and_binds_its_id(tmp_path):
    h = _route_harness(tmp_path, paused_campaign_id=MAIN_ID)
    response = asyncio.run(h.endpoints["/api/impedance"](phase="sitting", operator_notes=None))
    assert response["status"] == "started", response
    asyncio.run(h.scheduled[0])
    (path,) = _records(tmp_path)
    record = json.loads(path.read_text())
    assert (record["phase"], record["campaign_id"], record["sitting_number"]) == ("sitting", MAIN_ID, 1)
    assert h.baselines == [], "a sitting check is never a before-Run or after-Run scan"


def test_step7_judges_a_main_sitting_check_by_500k_and_3x_only_never_2x(tmp_path):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(bfm, _summary(_full(20.0)), phase="sitting", campaign_id=MAIN_ID)
    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id=MAIN_ID)
    assert contact["passed"] is True, contact["message"]
    policy = contact["detail"]["policy"]
    assert policy["absolute_max_kohm"] == 500.0 and policy["within_scan_max_to_median_ratio"] == 3.0
    assert policy["pair_checked"] is False
    assert "2x post/pre not applied" in contact["message"]
    assert contact["detail"]["contact_scan_source"] == "setup_scan"  # never a Run's own scan


# OLD -> SUCCESSOR (D-92 amended, human researcher 2026-11-17: "it should be only information
# not blocking anything"). Old: test_step7_a_failing_main_sitting_check_blocks_and_names_the_channels.
# Successor: the measurement still names the channels (strict verdict kept, shown), but the
# Arm/Re-arm mode (contact_required=False) passes it as information only, blocking False.
def test_step7_a_failing_main_sitting_check_names_the_channels_as_information_only(tmp_path):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(bfm, _summary(_full(20.0, CH03=612.4, CH09=75.0)), phase="sitting", campaign_id=MAIN_ID)
    strict = _contact_qualification_check(bfm, "emulator", paused_campaign_id=MAIN_ID)
    assert strict["passed"] is False  # the measurement itself is unchanged
    assert strict["detail"]["failed_channels"] == ["CH03", "CH09"]
    assert "CH03 612.4 kOhm is over the 500 kOhm absolute limit" in strict["message"]

    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id=MAIN_ID, contact_required=False)
    assert contact["passed"] is True, contact["message"]
    detail = contact["detail"]
    assert detail["blocking"] is False and detail["sitting_check_information_only"] is True
    assert detail["sitting_check_note"] == car.SITTING_CHECK_INFORMATION_ONLY_TEXT
    assert "CH03 612.4 kOhm" in detail["advisory_verdict"]["message"]  # shown, not blocking
    assert car.SITTING_CHECK_INFORMATION_ONLY_TEXT in contact["message"]


def test_step7_a_passing_main_sitting_check_is_also_marked_information_only(tmp_path):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(bfm, _summary(_full(20.0)), phase="sitting", campaign_id=MAIN_ID)
    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id=MAIN_ID, contact_required=False)
    assert contact["passed"] is True
    assert contact["detail"]["blocking"] is False
    assert contact["detail"]["sitting_check_note"] == car.SITTING_CHECK_INFORMATION_ONLY_TEXT


def test_a_runs_own_after_scan_still_applies_all_three_rules(tmp_path):
    pre = write_contact_record(_armed_board(tmp_path), _summary(_full(20.0)), data_root=tmp_path, phase="pre")
    post = write_contact_record(_armed_board(tmp_path), _summary(_full(20.0, CH04=55.0)),
                                data_root=tmp_path, phase="post")
    verdict = evaluate_contact_record(post, pre_record=pre)
    assert verdict["policy"]["pair_checked"] is True
    assert {f["rule"] for f in verdict["failures"]} >= {"postflight_to_preflight_max_ratio"}


# --------------------------------------------------- the Arm hook (manual path)
class FakeMain:
    def __init__(self, state="paused_by_gate", session=MAIN_ID, fingerprint="fp-1"):
        self._s = {"state": state, "controller_session_id": session, "runtime_fingerprint": fingerprint,
                   "accepted_count": 3, "current_formal_slot": 4}
        self.continued: list[str] = []

    def status(self):
        return dict(self._s)

    def retry_resume_refusal(self):
        return None

    async def continue_full_auto(self, *, operator_identity):
        self.continued.append(operator_identity)
        self._s["state"] = "running"
        return self.status()

    def loop_running(self):
        return True


@pytest.fixture()
def hook(tmp_path, monkeypatch):
    import main
    import eeg.routes_arm as routes_arm

    st = main.state
    h = st.campaign_rearm
    monkeypatch.setattr(h.orchestrator(), "status", lambda: {"state": "idle"})
    monkeypatch.setattr(h.orchestrator(), "_state", {**h.orchestrator()._idle_state(), "state": "idle"})  # read_fields (pm403)
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    live = {"fp": "fp-1"}
    monkeypatch.setattr(routes_arm, "_known_runtime_fingerprint", lambda _state: live["fp"])

    def use(controller):
        monkeypatch.setattr(st, "main_collection_controller", controller, raising=False)
        return controller

    return SimpleNamespace(state=st, hook=h, use=use, live=live)


def test_a_paused_main_campaign_offers_the_sitting_check(hook):
    hook.use(FakeMain())
    assert hook.hook.paused_purpose() == "main"
    assert hook.hook.paused_campaign_id() == MAIN_ID


@pytest.mark.parametrize("main_state", ["running", "idle", "collection_complete"])
def test_no_sitting_check_unless_main_is_paused(hook, main_state):
    hook.use(FakeMain(state=main_state))
    assert hook.hook.paused_campaign_id() is None


def test_manual_path_a_passing_arm_continues_the_same_main_campaign(hook):
    controller = hook.use(FakeMain())
    assert hook.hook.refusal("main") is None
    resume = asyncio.run(hook.hook.continue_after_arm("Dr Example"))
    assert resume["resumed"] is True, resume
    assert controller.continued == ["Dr Example"]
    assert controller.status()["controller_session_id"] == MAIN_ID


def test_a_code_change_still_refuses_a_main_resume(hook):
    hook.use(FakeMain(fingerprint="fp-1"))
    hook.live["fp"] = "fp-2"
    refusal = hook.hook.refusal("main")
    assert refusal is not None and "software" in refusal.lower()
    # D-87's carry-over is technical validation only: nothing is carried for Main.
    assert hook.hook.carryover_runtimes("main") == frozenset()


@pytest.mark.parametrize("frozen, live", [(None, "fp-1"), ("fp-1", None)])
def test_an_unknown_main_runtime_fails_closed(hook, frozen, live):
    hook.use(FakeMain(fingerprint=frozen))
    hook.live["fp"] = live
    assert hook.hook.refusal("main") is not None
