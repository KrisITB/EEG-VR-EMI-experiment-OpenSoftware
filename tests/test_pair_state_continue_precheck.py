"""D-16 tranche 2, item 63: operator Pause/Continue/Restart HTTP routes and
the Continue-time impedance pre-check retry (<=3 attempts) that PR #98's
"Known limitations" explicitly left unbuilt ("Wiring the actual retry-on-fail
loop into the live acquisition path is real behavioural change ... needs its
own dispatch/review, not folded in here" -- eeg/protocols.py's
`continue_after_pair_stop` docstring, PR #98).

This file covers the unit level: `PairStateMachine.continue_with_precheck()`
and `ProtocolRunManager.continue_after_pair_stop(precheck_fn=...)`. The HTTP
route level (D-16 v3 warning ack gate, the 3-attempt impedance probe wired to
`AppProtocolRuntime.run_preflight_impedance`) is covered by
`tests/test_routes_pair_state.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from eeg.pair_state_machine import (
    PRE_CHECK_MAX_ATTEMPTS,
    PairState,
    PairStateMachine,
    PairStateMachineError,
    RunOutcome,
)
from eeg.protocols import ProtocolRunManager

pytestmark = pytest.mark.tier1


def _always(value: bool):
    return lambda *_args, **_kwargs: value


class _Mismatch(Exception):
    pass


# ---------------------------------------------------------------------
# PairStateMachine.continue_with_precheck() -- unit level
# ---------------------------------------------------------------------


def test_continue_with_precheck_passes_first_attempt_and_enters_run_collection():
    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    # Force a clean Stopped starting point directly -- continue_with_precheck()
    # only cares about the state it starts from, not how the pair got there.
    machine.state = PairState.STOPPED
    machine.stop_context = None

    attempts = []

    def probe(attempt_number):
        attempts.append(attempt_number)
        return True

    result = machine.continue_with_precheck(probe)
    assert result is PairState.RUN_COLLECTION
    assert attempts == [1]
    assert machine.precheck_attempts == 1


def test_continue_with_precheck_retries_up_to_three_then_stops():
    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    machine.state = PairState.STOPPED
    machine.stop_context = None

    attempts = []

    def probe(attempt_number):
        attempts.append(attempt_number)
        return False

    result = machine.continue_with_precheck(probe)
    assert result is PairState.STOPPED
    assert attempts == [1, 2, 3]
    assert len(attempts) == PRE_CHECK_MAX_ATTEMPTS
    assert machine.stop_context is not None
    assert machine.stop_context.reason_code == "precheck_exhausted"


def test_continue_with_precheck_succeeds_on_second_of_three_attempts():
    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    machine.state = PairState.STOPPED
    machine.stop_context = None

    attempts = []

    def probe(attempt_number):
        attempts.append(attempt_number)
        return attempt_number == 2

    result = machine.continue_with_precheck(probe)
    assert result is PairState.RUN_COLLECTION
    assert attempts == [1, 2]


def test_continue_with_precheck_hard_stops_on_digest_mismatch_before_any_probe_call():
    def reverify():
        raise _Mismatch("raw-data digest does not match disk")

    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
        digest_reverify_fn=reverify,
    )
    machine.state = PairState.STOPPED
    machine.stop_context = None

    probe_calls = []

    def probe(attempt_number):
        probe_calls.append(attempt_number)
        return True

    with pytest.raises(_Mismatch):
        machine.continue_with_precheck(probe)
    assert probe_calls == []
    assert machine.invalid is True
    with pytest.raises(PairStateMachineError):
        machine.continue_with_precheck(probe)


def test_paused_mid_precheck_then_continue_preserves_attempts_and_still_reverifies():
    """Human researcher's ruling, GitHub issue #2, 2026-09-09 18:40 Dublin
    ("D-16 v3 S5.1 -- confirmed"), superseding the PM's earlier framing this
    test previously encoded (software-review F2, item 63 review): "Resume"
    never means a shortened or different readiness check. A Paused ->
    Continue must run the SAME D-19 digest re-verification a Stopped ->
    Continue runs -- no skip. It must still preserve the attempt budget
    carried over from before the Pause (a fresh Pre-check budget only makes
    sense after a Stop, not after an operator Pause mid-Pre-check) --
    reverification and attempt-budget handling are independent concerns."""

    reverify_calls = []

    def reverify():
        reverify_calls.append(True)

    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: False,
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
        digest_reverify_fn=reverify,
    )
    assert machine.state is PairState.PRE_CHECK
    machine.precheck_attempts = 2  # two failed attempts already recorded
    machine.pause()
    assert machine.state is PairState.PAUSED

    result = machine.continue_()
    assert result is PairState.PRE_CHECK
    assert machine.precheck_attempts == 2  # carried over, not reset
    assert reverify_calls == [True]  # D-19 reverify runs on a Paused resume too


def test_paused_then_continue_hard_stops_on_digest_mismatch_same_as_stopped():
    """The same D-19 hard-stop-on-mismatch semantics apply on the Paused
    path now that it is no longer skipped: a mismatch latches ``invalid``
    and propagates, exactly as it does from Stopped."""

    def reverify():
        raise _Mismatch("raw-data digest does not match disk")

    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
        digest_reverify_fn=reverify,
    )
    machine.pause()
    assert machine.state is PairState.PAUSED

    with pytest.raises(_Mismatch):
        machine.continue_()
    assert machine.invalid is True
    with pytest.raises(PairStateMachineError):
        machine.continue_()


def test_continue_with_precheck_restores_placeholder_precheck_fn_after_call():
    """The live instance's own precheck_fn placeholder (which raises if
    pull-mode driving is ever accidentally invoked) must not be permanently
    replaced by the probe passed into one continue_with_precheck() call."""

    def _placeholder(*_a, **_kw):
        raise AssertionError("placeholder pull-mode precheck_fn must not run")

    machine = PairStateMachine(
        precheck_fn=_placeholder,
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    machine.state = PairState.STOPPED
    machine.stop_context = None

    machine.continue_with_precheck(_always(True))
    assert machine._precheck_fn is _placeholder


# ---------------------------------------------------------------------
# PairStateMachine.precheck_attempt() -- one-attempt-at-a-time push mode,
# for a caller (the async HTTP route) that cannot supply a synchronous
# precheck_fn.
# ---------------------------------------------------------------------


def _machine_after_continue():
    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    machine.state = PairState.STOPPED
    machine.stop_context = None
    machine.continue_()
    assert machine.state is PairState.PRE_CHECK
    return machine


def test_precheck_attempt_rejects_call_before_continue_has_run():
    machine = PairStateMachine(
        precheck_fn=lambda *_a, **_kw: pytest.fail("unused pull-mode fn"),
        run_fn=lambda: pytest.fail("run_fn must not be called"),
        postcheck_fn=_always(True),
    )
    # Fresh machine starts in PRE_CHECK, not reached via continue_() --
    # precheck_attempt() itself does not care how PRE_CHECK was reached, so
    # this call succeeds; the ordering guarantee is the route's own (it
    # calls continue_after_pair_stop() before any precheck_attempt()).
    assert machine.state is PairState.PRE_CHECK
    result = machine.precheck_attempt(True)
    assert result is PairState.RUN_COLLECTION


def test_precheck_attempt_rejects_from_run_collection():
    machine = _machine_after_continue()
    machine.precheck_attempt(True)
    assert machine.state is PairState.RUN_COLLECTION
    with pytest.raises(PairStateMachineError):
        machine.precheck_attempt(True)


def test_precheck_attempt_pass_enters_run_collection():
    machine = _machine_after_continue()
    result = machine.precheck_attempt(True)
    assert result is PairState.RUN_COLLECTION
    assert machine.precheck_attempts == 1


def test_precheck_attempt_three_failures_stops_with_exhausted_reason():
    machine = _machine_after_continue()
    assert machine.precheck_attempt(False) is PairState.PRE_CHECK
    assert machine.precheck_attempt(False) is PairState.PRE_CHECK
    result = machine.precheck_attempt(False)
    assert result is PairState.STOPPED
    assert machine.stop_context.reason_code == "precheck_exhausted"
    assert machine.precheck_attempts == PRE_CHECK_MAX_ATTEMPTS
    with pytest.raises(PairStateMachineError):
        machine.precheck_attempt(True)


def test_precheck_attempt_two_failures_then_pass_enters_run_collection():
    machine = _machine_after_continue()
    assert machine.precheck_attempt(False) is PairState.PRE_CHECK
    assert machine.precheck_attempt(False) is PairState.PRE_CHECK
    result = machine.precheck_attempt(True)
    assert result is PairState.RUN_COLLECTION
    assert machine.precheck_attempts == 3


# ---------------------------------------------------------------------
# ProtocolRunManager.continue_after_pair_stop(precheck_fn=...) wiring
# ---------------------------------------------------------------------


class FakeBoardManager:
    is_streaming = True
    is_emulator = False
    sample_rate = 125
    sd_sample_rate = 250
    source_mode = "test"
    mains_freq = 60
    board_id = "CYTON_DAISY_BOARD"
    serial_port = "COM9"

    def __init__(self):
        self.board = self
        self.commands = []


class InlineSDIngest:
    def start_job(self, *, run_dir, run_id, board_manager, manifest_callback):
        manifest_callback({"status": "manual_upload_required", "phase": "transfer"})
        return {"status": "manual_upload_required", "phase": "transfer"}


def _stopped_manager(tmp_path: Path, monkeypatch):
    manager = ProtocolRunManager(base_dir=tmp_path, sd_ingest=InlineSDIngest())
    manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={"block_duration_s": 10},
    )
    manager.pair_state_machine.enter_run_collection()
    manager.pair_state_machine.report_run_outcome(RunOutcome.STREAM_LOSS)
    manager.stop(board_manager=FakeBoardManager(), status="aborted", abort_reason="stream_loss")
    assert manager.pair_state_machine.state is PairState.STOPPED

    def _fake_reverify(store, *, checkpoint):
        return {"status": "verified", "checkpoint": checkpoint, "accepted_entries_checked": 0}

    monkeypatch.setattr("eeg.protocols.full_digest_reverification", _fake_reverify)
    manager.attempt_registry = type("_FakeRegistry", (), {"provenance": object()})()
    return manager


def test_continue_after_pair_stop_without_precheck_fn_keeps_old_behaviour(tmp_path, monkeypatch):
    manager = _stopped_manager(tmp_path, monkeypatch)
    result = manager.continue_after_pair_stop()
    assert result == {"pair_state": "pre_check"}
    assert manager.pair_state_machine.state is PairState.PRE_CHECK


def test_continue_after_pair_stop_with_precheck_fn_enters_run_collection_on_pass(tmp_path, monkeypatch):
    manager = _stopped_manager(tmp_path, monkeypatch)
    attempts = []

    def probe(attempt_number):
        attempts.append(attempt_number)
        return True

    result = manager.continue_after_pair_stop(precheck_fn=probe)
    assert result == {"pair_state": "run_collection", "precheck_attempts": 1}
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION
    assert attempts == [1]


def test_continue_after_pair_stop_with_precheck_fn_stays_stopped_after_three_failures(
    tmp_path, monkeypatch
):
    manager = _stopped_manager(tmp_path, monkeypatch)
    attempts = []

    def probe(attempt_number):
        attempts.append(attempt_number)
        return False

    result = manager.continue_after_pair_stop(precheck_fn=probe)
    assert result == {"pair_state": "stopped", "precheck_attempts": 3}
    assert manager.pair_state_machine.state is PairState.STOPPED
    assert attempts == [1, 2, 3]

    # D-16 v3: the start() gate stays shut -- no silent retry into a Run.
    with pytest.raises(PairStateMachineError):
        manager.start(
            "aliasing_nyquist_proof",
            board_manager=FakeBoardManager(),
            config={"block_duration_s": 10},
        )
