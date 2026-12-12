"""Route-level tests for item 63's Pause/Continue/Restart HTTP routes
(`eeg/routes_pair_state.py`).

Lightweight fakes for `state`/`bfm`/`ws_mgr` (same style as
`tests/test_pre_run_validation_route.py`) around a real
`ProtocolRunManager` -- these routes are thin orchestration over the
already-unit-tested `PairStateMachine`/`ProtocolRunManager` methods
(`tests/test_pair_state_continue_precheck.py`,
`tests/test_pair_state_wiring.py`), so what needs covering here is the
route's own behaviour: the D-16 v3 `ack_warning` gate, HTTP status codes,
and the digest-reverify-before-any-probe ordering, not impedance policy
itself (`impedance_exclusion_reasons` is monkeypatched to a deterministic
pass/fail sequence -- the real policy is `[EEG]`'s territory and is
exercised by its own test suite).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import eeg.routes_pair_state as routes_pair_state
from eeg.pair_state_machine import PairState, RunOutcome
from eeg.protocols import ProtocolRunManager
from eeg.routes_pair_state import register_pair_state_routes

pytestmark = pytest.mark.tier1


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


class FakeProtocolRuntime:
    """Stands in for AppProtocolRuntime.run_preflight_impedance -- returns
    a fixed sequence of (fake) summaries; pass/fail is decided by the
    monkeypatched impedance_exclusion_reasons, not by this fixture."""

    def __init__(self):
        self.calls = 0

    async def run_preflight_impedance(self, run_id, hypothesis_name):
        self.calls += 1
        return {"call": self.calls, "run_id": run_id, "hypothesis_name": hypothesis_name}


class FakeWSManager:
    def __init__(self):
        self.broadcasts = []

    async def broadcast(self, message):
        self.broadcasts.append(message)


class _FakeState:
    def __init__(self, protocols, protocol_runtime):
        self.protocols = protocols
        self.protocol_runtime = protocol_runtime


@pytest.fixture(autouse=True)
def _default_passing_readiness(monkeypatch):
    """Item 3 (D-16 v3 S5.1): every test in this module gets an
    all-gates-pass readiness stand-in by default (see
    ``_passing_readiness_checks`` below) -- this file's fakes do not model
    a real device/policy state, and these tests are about the
    impedance-attempt loop, D-19 reverify ordering and input_type binding,
    not full-readiness admission. A test that specifically wants a failing
    readiness gate (the CONT-01/02/03/04 regressions) overrides this with
    its own ``monkeypatch.setattr("eeg.routes_pair_state.build_readiness_checks", ...)``
    call after requesting this fixture implicitly (autouse means the
    override in the test body simply runs later and wins)."""

    monkeypatch.setattr(
        "eeg.routes_pair_state.build_readiness_checks",
        lambda state, bfm: _passing_readiness_checks(),
    )


def _passing_readiness_checks() -> dict:
    """Item 3 (D-16 v3 S5.1): a stand-in for
    ``eeg.routes_pre_run.build_readiness_checks(state, bfm)`` where every
    gate passes -- the realistic baseline for these pre-existing tests,
    which are about the impedance-attempt loop, D-19 reverify ordering and
    input_type binding, not about full-readiness admission (that is
    ``tests/test_continue_readiness.py``'s job). Patched in via
    ``monkeypatch.setattr("eeg.routes_pair_state.build_readiness_checks",
    ...)`` so ``register_pair_state_routes`` never has to reach into the
    real device/board/policy state these lightweight fakes do not model."""

    def _passed(message: str):
        def _check() -> dict:
            return {"passed": True, "message": message, "detail": {}}

        return _check

    return {
        "connections": _passed("connected"),
        "device_liveness": _passed("live"),
        "policy": _passed("approved"),
        "protocol_readiness": _passed("ready"),
        "link_readiness": _passed("linked"),
    }


def _stopped_manager(tmp_path: Path, monkeypatch) -> ProtocolRunManager:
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


def _client(tmp_path: Path, monkeypatch, *, exclusion_reasons_sequence):
    """exclusion_reasons_sequence: list of lists -- one entry consumed per
    `impedance_exclusion_reasons()` call made by the real, unified
    `ProtocolRunManager.evaluate_impedance_acceptance()` (item 63
    fix-forward, PR #105 -- this route no longer reimplements its own
    numeric-ceiling acceptance decision; see `eeg/protocols.py`). The
    manager these tests build via `_stopped_manager()` never sets
    `input_type`, so it resolves to `synthetic_fixture` and the acceptance
    decision's exclusion_reasons come straight from
    `eeg.preregistration_qc.impedance_exclusion_reasons` -- monkeypatched
    here at its one real source, not at a route-level copy."""

    manager = _stopped_manager(tmp_path, monkeypatch)
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)

    calls = {"n": 0}

    def _fake_exclusion_reasons(summary, phase, *, limit_kohm):
        idx = calls["n"]
        calls["n"] += 1
        return list(exclusion_reasons_sequence[idx])

    monkeypatch.setattr("eeg.protocols.impedance_exclusion_reasons", _fake_exclusion_reasons)
    monkeypatch.setattr(
        "eeg.routes_pair_state.build_readiness_checks",
        lambda state, bfm: _passing_readiness_checks(),
    )

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    return TestClient(app), manager, runtime, bfm


# ---------------------------------------------------------------------
# GET /api/protocols/pair-state
# ---------------------------------------------------------------------


def test_get_pair_state_reports_stopped_with_stop_context(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(tmp_path, monkeypatch, exclusion_reasons_sequence=[])
    resp = client.get("/api/protocols/pair-state")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "stopped"
    assert body["stop_context"]["reason_code"] == "stream_loss"


# ---------------------------------------------------------------------
# POST /api/protocols/pair-state/continue
# ---------------------------------------------------------------------


def test_continue_refused_without_ack_warning(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(tmp_path, monkeypatch, exclusion_reasons_sequence=[])
    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": False},
    )
    assert resp.status_code == 400
    assert "ack_warning" in resp.json()["error"]
    # No digest reverify, no probe attempt: state is untouched.
    assert manager.pair_state_machine.state is PairState.STOPPED
    assert runtime.calls == 0


def test_continue_passes_on_first_impedance_attempt(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(
        tmp_path, monkeypatch, exclusion_reasons_sequence=[[]]
    )
    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert body["precheck_attempts"] == 1
    assert len(body["precheck_probe_log"]) == 1
    assert body["precheck_probe_log"][0]["passed"] is True
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION
    assert runtime.calls == 1


def test_continue_retries_up_to_three_impedance_attempts_then_passes(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(
        tmp_path,
        monkeypatch,
        exclusion_reasons_sequence=[["CH01 railed"], ["CH01 railed"], []],
    )
    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert body["precheck_attempts"] == 3
    assert [entry["passed"] for entry in body["precheck_probe_log"]] == [False, False, True]
    assert runtime.calls == 3


def test_continue_stays_stopped_after_three_failed_impedance_attempts(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(
        tmp_path,
        monkeypatch,
        exclusion_reasons_sequence=[["CH01 railed"], ["CH01 railed"], ["CH01 railed"]],
    )
    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "stopped"
    assert body["precheck_attempts"] == 3
    assert runtime.calls == 3
    assert manager.pair_state_machine.state is PairState.STOPPED
    # D-16 v3: still refused, never a silent retry into a fresh Run.
    with pytest.raises(Exception):
        manager.start(
            "aliasing_nyquist_proof",
            board_manager=FakeBoardManager(),
            config={"block_duration_s": 10},
        )


def test_continue_records_failed_attempts_and_stops_when_board_never_streams(tmp_path, monkeypatch):
    """CONT-04 (PR #123): a probe precondition failure ("board not
    streaming") is now a *recorded failed attempt*, not a strand -- it
    counts toward the <=3-attempt budget exactly like any other failed
    attempt, and the pair reaches Stopped (a 200, same shape every other
    exhausted-budget path uses) rather than propagating as a bare 409 that
    leaves the machine's attempt count and durable evidence out of sync
    with what actually happened. This replaces the pre-item-3 behaviour
    (a single un-recorded RuntimeError -> 409, attempts never incremented)."""

    client, manager, runtime, bfm = _client(
        tmp_path, monkeypatch, exclusion_reasons_sequence=[[], [], []]
    )
    bfm.is_streaming = False
    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "stopped"
    assert body["precheck_attempts"] == 3
    assert runtime.calls == 0
    assert manager.pair_state_machine.state is PairState.STOPPED
    assert all(
        entry["stage"] == "impedance_probe" and entry["passed"] is False
        for entry in body["precheck_probe_log"]
    )
    # Recoverable, not permanently stuck: a later Continue (once the board
    # streams again) is refused only by the ordinary "not Stopped/Paused"
    # rule, never by a leftover pre_check strand.
    assert manager.pair_state_machine.state in (PairState.STOPPED, PairState.PAUSED)


def test_continue_digest_mismatch_never_runs_a_probe_attempt(tmp_path, monkeypatch):
    manager = _stopped_manager(tmp_path, monkeypatch)

    def _mismatch(store, *, checkpoint):
        from eeg.contracts.digest_reverification import DigestMismatchError

        raise DigestMismatchError(
            run_id="run-x", attempt_id="attempt-1", check="raw_data_digest", reason="disk changed"
        )

    monkeypatch.setattr("eeg.protocols.full_digest_reverification", _mismatch)

    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    monkeypatch.setattr("eeg.protocols.impedance_exclusion_reasons", lambda *a, **kw: [])

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 409
    assert runtime.calls == 0
    assert manager.pair_state_machine.invalid is True


# ---------------------------------------------------------------------
# POST /api/protocols/pair-state/pause and /restart
# ---------------------------------------------------------------------


def test_pause_rejected_from_stopped(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(tmp_path, monkeypatch, exclusion_reasons_sequence=[])
    resp = client.post("/api/protocols/pair-state/pause", json={})
    assert resp.status_code == 409


def test_pause_from_run_collection_succeeds(tmp_path, monkeypatch):
    manager = _stopped_manager(tmp_path, monkeypatch)
    manager.restart_pair_state()
    manager.pair_state_machine.enter_run_collection()
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post("/api/protocols/pair-state/pause", json={})
    assert resp.status_code == 200
    assert resp.json()["pair_state"] == "paused"
    assert manager.pair_state_machine.state is PairState.PAUSED


def test_restart_refused_without_ack_warning(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(tmp_path, monkeypatch, exclusion_reasons_sequence=[])
    resp = client.post("/api/protocols/pair-state/restart", json={"ack_warning": False})
    assert resp.status_code == 400
    assert manager.pair_state_machine.state is PairState.STOPPED


def test_restart_with_ack_warning_resets_to_pre_check(tmp_path, monkeypatch):
    client, manager, runtime, bfm = _client(tmp_path, monkeypatch, exclusion_reasons_sequence=[])
    resp = client.post("/api/protocols/pair-state/restart", json={"ack_warning": True})
    assert resp.status_code == 200
    assert resp.json()["pair_state"] == "pre_check"
    assert manager.pair_state_machine.state is PairState.PRE_CHECK


# ---------------------------------------------------------------------
# F1/F2/F3/F6 regressions (eeg-review, PR #105) -- human researcher's
# ruling, GitHub issue #2, 2026-09-09 18:40 Dublin ("D-16 v3 S5.1 --
# confirmed"): Continue from Paused runs the same readiness gate, the ≤3
# retry rule applies to that check with full durable evidence (including on
# the 409 path), and an unsupported input_type is refused rather than
# evaluated against the wrong criterion.
# ---------------------------------------------------------------------


def _paused_mid_precheck_manager(tmp_path, monkeypatch, *, spent_attempts: int) -> ProtocolRunManager:
    manager = ProtocolRunManager(base_dir=tmp_path, sd_ingest=InlineSDIngest())
    manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={"block_duration_s": 10},
    )
    assert manager.pair_state_machine.state is PairState.PRE_CHECK
    for _ in range(spent_attempts):
        manager.pair_state_machine.precheck_attempt(False)
    assert manager.pair_state_machine.state is PairState.PRE_CHECK
    assert manager.pair_state_machine.precheck_attempts == spent_attempts
    manager.pause_pair_state()
    assert manager.pair_state_machine.state is PairState.PAUSED

    def _fake_reverify(store, *, checkpoint):
        return {"status": "verified", "checkpoint": checkpoint, "accepted_entries_checked": 0}

    monkeypatch.setattr("eeg.protocols.full_digest_reverification", _fake_reverify)
    manager.attempt_registry = type("_FakeRegistry", (), {"provenance": object()})()
    return manager


def _client_for(manager: ProtocolRunManager, monkeypatch, *, exclusion_reasons_sequence):
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)

    calls = {"n": 0}

    def _fake_exclusion_reasons(summary, phase, *, limit_kohm):
        idx = calls["n"]
        calls["n"] += 1
        return list(exclusion_reasons_sequence[idx])

    monkeypatch.setattr("eeg.protocols.impedance_exclusion_reasons", _fake_exclusion_reasons)
    monkeypatch.setattr(
        "eeg.routes_pair_state.build_readiness_checks",
        lambda state, bfm: _passing_readiness_checks(),
    )

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    return TestClient(app), runtime, bfm


def test_continue_from_paused_mid_precheck_bounds_remaining_attempts(tmp_path, monkeypatch):
    """F3 reproduction (eeg-review, PR #105): a Paused resume carrying 2
    spent attempts must run only the 1 remaining probe, not a fresh 3 --
    and must not 409 with `precheck_attempt() called from unexpected state`
    from over-running the loop past the machine's own transition out of
    Pre-check."""

    manager = _paused_mid_precheck_manager(tmp_path, monkeypatch, spent_attempts=2)
    client, runtime, bfm = _client_for(manager, monkeypatch, exclusion_reasons_sequence=[[]])

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert body["precheck_attempts"] == 3
    assert len(body["precheck_probe_log"]) == 1
    assert runtime.calls == 1
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION


def test_continue_from_paused_mid_precheck_still_reverifies_digest(tmp_path, monkeypatch):
    """Companion to the pair_state_machine-level regression: the route's
    own Continue-from-Paused path must reach the D-19 reverify too, not
    just the state machine in isolation."""

    manager = _paused_mid_precheck_manager(tmp_path, monkeypatch, spent_attempts=2)
    reverify_calls = []
    real_reverify = manager._digest_reverify_for_pair_resume

    def _spy_reverify():
        reverify_calls.append(True)
        return real_reverify()

    manager.pair_state_machine._digest_reverify_fn = _spy_reverify
    client, runtime, bfm = _client_for(manager, monkeypatch, exclusion_reasons_sequence=[[]])

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    assert reverify_calls == [True]


def test_continue_from_paused_mid_precheck_exhausting_budget_writes_full_evidence_on_409(
    tmp_path, monkeypatch
):
    """F2/F3 (eeg-review, PR #105): when the 1 remaining attempt also
    fails, the pair goes to Stopped (a 200 with pair_state=="stopped", the
    route's own "still refused" shape -- not a bare 500/409 from an
    over-run loop) and the session-log write still carries the full
    per-attempt evidence (exclusion reasons, channel values, applied
    limit + source), not just a bare pass/fail + attempt count."""

    manager = _paused_mid_precheck_manager(tmp_path, monkeypatch, spent_attempts=2)
    logged: list[tuple[str, dict]] = []
    real_log = manager._pair_state_session_log

    def _spy_log(entry_type, payload):
        logged.append((entry_type, payload))
        return real_log(entry_type, payload)

    monkeypatch.setattr(manager, "_pair_state_session_log", _spy_log)
    client, runtime, bfm = _client_for(
        manager, monkeypatch, exclusion_reasons_sequence=[["CH01 railed"]]
    )

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "stopped"
    assert body["precheck_attempts"] == 3
    assert manager.pair_state_machine.state is PairState.STOPPED

    precheck_entries = [
        payload for entry_type, payload in logged if entry_type == "pair_state_continue_precheck"
    ]
    assert len(precheck_entries) == 1
    payload = precheck_entries[0]
    assert payload["result_state"] == "stopped"
    assert payload["precheck_attempts"] == 3
    assert len(payload["attempts"]) == 1
    attempt = payload["attempts"][0]
    assert attempt["passed"] is False
    assert attempt["exclusion_reasons"] == ["CH01 railed"]
    assert "channels" in attempt
    assert attempt["warning_cutoff_kohm"] is not None
    assert attempt["impedance_policy_status"] == "synthetic_fixture"
    assert attempt["measurement_method"] is not None


def _phantom_pass_channels() -> dict:
    """16 phantom channel readings that pass the real phantom-contact
    policy (non-formal purpose, so the v2 measurement-record requirement
    does not apply -- see `evaluate_impedance_acceptance()`'s
    `formal_impedance_path` branch)."""

    from eeg.phantom_impedance_policy import applied_phantom_limit

    limit = applied_phantom_limit("preflight_absolute_max")["limit"]
    value = min(150.0, limit / 2.0)
    return {
        f"CH{index:02d}": {
            "z_kohm": value,
            "evaluable": True,
            "layer_b": {"evaluable": True},
            "railed": False,
            "saturated": False,
        }
        for index in range(1, 17)
    }


class FakePhantomProtocolRuntime:
    """Like `FakeProtocolRuntime`, but returns a phantom-shaped summary --
    proves item 63's Continue route reaches the phantom-contact
    quality-warning branch (`evaluate_impedance_acceptance()`), not the
    numeric-ceiling-only branch it used to implement for every input_type
    (eeg-review F1, PR #105)."""

    def __init__(self, *, channels: dict):
        self.calls = 0
        self._channels = channels

    async def run_preflight_impedance(self, run_id, hypothesis_name):
        self.calls += 1
        return {"channels": self._channels}


def test_continue_watermelon_phantom_uses_phantom_contact_branch_not_numeric_ceiling(
    tmp_path, monkeypatch
):
    """item 63 fix-forward (PR #105, resolving eeg-review F1): a
    `watermelon_phantom` Continue resume must be judged against the
    phantom-contact quality-warning branch -- not refused outright
    (`UnsupportedResumeInputType` is gone), and not evaluated against the
    numeric-ceiling criterion synthetic_fixture uses. A passing phantom
    scan (16 valid channels under the real policy ceiling) passes; the
    route never touches `impedance_exclusion_reasons` for this input_type
    (monkeypatching it to always-fail here would break the numeric-ceiling
    path but must not affect the phantom path)."""

    manager = _stopped_manager(tmp_path, monkeypatch)
    runtime = FakePhantomProtocolRuntime(channels=_phantom_pass_channels())
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)

    # If the route were still using the numeric-ceiling branch for this
    # input_type, this would force every attempt to fail -- it must have no
    # effect on the phantom branch.
    monkeypatch.setattr(
        "eeg.protocols.impedance_exclusion_reasons",
        lambda summary, phase, *, limit_kohm: ["numeric-ceiling branch reached -- wrong for phantom"],
    )

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={
            "hypothesis_name": "aliasing_nyquist_proof",
            "ack_warning": True,
            "input_type": "watermelon_phantom",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert body["precheck_attempts"] == 1
    attempt = body["precheck_probe_log"][0]
    assert attempt["passed"] is True
    assert attempt["exclusion_reasons"] == []
    assert attempt["impedance_policy_status"] not in ("synthetic_fixture", None)
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION


def test_continue_watermelon_phantom_fails_on_phantom_quality_warning(tmp_path, monkeypatch):
    """The same phantom branch genuinely excludes a bad phantom scan (a
    channel over the real policy ceiling) -- proving pass/fail is decided
    by the phantom-contact policy, not silently accepted."""

    channels = _phantom_pass_channels()
    from eeg.phantom_impedance_policy import applied_phantom_limit

    limit = applied_phantom_limit("preflight_absolute_max")["limit"]
    channels["CH03"]["z_kohm"] = limit + 50.0

    manager = _stopped_manager(tmp_path, monkeypatch)
    runtime = FakePhantomProtocolRuntime(channels=channels)
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={
            "hypothesis_name": "aliasing_nyquist_proof",
            "ack_warning": True,
            "input_type": "watermelon_phantom",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    # 3 failing attempts (same bad reading every time) -> Stopped.
    assert body["pair_state"] == "stopped"
    assert body["precheck_attempts"] == 3
    assert all(entry["passed"] is False for entry in body["precheck_probe_log"])
    assert all(entry["exclusion_reasons"] for entry in body["precheck_probe_log"])
    assert any(
        warning["channel"] == "CH03"
        for entry in body["precheck_probe_log"]
        for warning in entry["quality_warnings"]
    )


def test_continue_pass_caches_resume_record_so_next_start_skips_a_second_hardware_check(
    tmp_path, monkeypatch
):
    """D-16 v3 S5.1 item 3 (human researcher's ruling, GitHub issue #2,
    2026-09-09 18:40 Dublin): the passed Continue resume check is the
    pre-flight the recollected pair's start() consumes -- not a second,
    unretried check. A passing Continue attempt must cache its measured
    summary (`ProtocolRunManager.cache_resume_preflight_record()`) keyed to
    the resumed hypothesis/input_type/scientific_purpose, ready for
    `consume_pending_preflight_record()` to pick up -- proven here without
    going through the full conductor/start() plumbing (that path is
    covered at the protocol_execution.py level, see
    `tests/test_aliasing_protocols.py`)."""

    manager = _stopped_manager(tmp_path, monkeypatch)
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    monkeypatch.setattr("eeg.protocols.impedance_exclusion_reasons", lambda *a, **k: [])

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION

    # The record is there, matches this exact pair, and is consumed
    # (popped) exactly once.
    record = manager.consume_pending_preflight_record(
        hypothesis_name="aliasing_nyquist_proof",
        input_type="synthetic_fixture",
        scientific_purpose="",
    )
    assert record is not None
    assert record["summary"] == {
        "call": 1,
        "run_id": routes_pair_state._PRECHECK_PROBE_RUN_ID,
        "hypothesis_name": "aliasing_nyquist_proof",
    }
    assert manager.consume_pending_preflight_record(
        hypothesis_name="aliasing_nyquist_proof",
        input_type="synthetic_fixture",
        scientific_purpose="",
    ) is None


# ---------------------------------------------------------------------
# F1/F5 regressions (eeg-review, PR #105, second review at 03a14a8a): the
# resume acceptance criteria are the pair's own recorded declaration, not
# a caller-chosen field, and human_or_other is refused unconditionally on
# resume, matching the fresh-start conductor gate.
# ---------------------------------------------------------------------


def _stopped_manager_with_input_type(
    tmp_path: Path, monkeypatch, *, input_type: str, scientific_purpose: str = ""
) -> ProtocolRunManager:
    manager = ProtocolRunManager(base_dir=tmp_path, sd_ingest=InlineSDIngest())
    manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={
            "block_duration_s": 10,
            "input_type": input_type,
            "scientific_purpose": scientific_purpose,
        },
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


def test_continue_refuses_input_type_that_disagrees_with_recorded_config(tmp_path, monkeypatch):
    """eeg-review F1 (PR #105, BLOCKER): a `watermelon_phantom` pair must
    not be resumable under a caller-supplied `synthetic_fixture` (the
    weakest criterion, and the payload field's old default) -- the route
    refuses the Continue outright rather than judging the resume against
    the wrong criterion."""

    manager = _stopped_manager_with_input_type(
        tmp_path, monkeypatch, input_type="watermelon_phantom"
    )
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={
            "hypothesis_name": "aliasing_nyquist_proof",
            "ack_warning": True,
            "input_type": "synthetic_fixture",
        },
    )
    assert resp.status_code == 409
    assert "input_type" in resp.json()["error"]
    assert runtime.calls == 0
    assert manager.pair_state_machine.state is PairState.STOPPED


def test_continue_omitting_input_type_derives_it_from_recorded_config(tmp_path, monkeypatch):
    """eeg-review F1 (PR #105): omitting `input_type` entirely (the
    realistic operator-panel case, no UI exists yet -- eeg-review, first
    review) must judge the resume against the pair's OWN recorded
    `watermelon_phantom` criteria, not silently fall back to the weaker
    `synthetic_fixture` default."""

    manager = _stopped_manager_with_input_type(
        tmp_path, monkeypatch, input_type="watermelon_phantom"
    )
    runtime = FakePhantomProtocolRuntime(channels=_phantom_pass_channels())
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    # If the route fell back to synthetic_fixture, this would force every
    # attempt to fail via the numeric-ceiling branch -- it must have no
    # effect once the phantom branch is correctly selected.
    monkeypatch.setattr(
        "eeg.protocols.impedance_exclusion_reasons",
        lambda summary, phase, *, limit_kohm: ["wrong branch reached"],
    )

    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert body["precheck_probe_log"][0]["impedance_policy_status"] not in (
        "synthetic_fixture", None,
    )


def test_continue_matching_input_type_is_accepted(tmp_path, monkeypatch):
    """A supplied `input_type` that agrees with the recorded config is not
    treated as a mismatch."""

    manager = _stopped_manager_with_input_type(tmp_path, monkeypatch, input_type="dummy_load")
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={
            "hypothesis_name": "aliasing_nyquist_proof",
            "ack_warning": True,
            "input_type": "dummy_load",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["pair_state"] == "run_collection"


def test_continue_refuses_human_or_other_unconditionally(tmp_path, monkeypatch):
    """eeg-review F5 (PR #105): resume refuses `human_or_other`
    unconditionally, matching the fresh-start conductor gate
    (`eeg/protocol_execution.py`'s `_run_automatic_impedance`) -- not only
    when `scientific_purpose == MAIN_EXPERIMENT`, which is what the
    canonical `evaluate_impedance_acceptance()` alone would give resume."""

    manager = _stopped_manager_with_input_type(
        tmp_path, monkeypatch, input_type="human_or_other", scientific_purpose="technical_validation"
    )
    runtime = FakeProtocolRuntime()
    bfm = FakeBoardManager()
    ws_mgr = FakeWSManager()
    state = _FakeState(manager, runtime)
    app = FastAPI()
    register_pair_state_routes(app, state, bfm, ws_mgr)
    client = TestClient(app)

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 409
    assert "human" in resp.json()["error"].lower()
    assert runtime.calls == 0
    assert manager.pair_state_machine.state is PairState.STOPPED


# ---------------------------------------------------------------------
# F2 regression (eeg-review, PR #105, second review at 03a14a8a, BLOCKER):
# Continue after a Pause taken from Run collection must run the readiness
# gate, not resume with zero impedance probes.
# ---------------------------------------------------------------------


def test_continue_after_pause_from_run_collection_runs_readiness_check(tmp_path, monkeypatch):
    """Reviewer's own repro: 'IMPEDANCE PROBE CALLS: 0, no session-log
    entry' for a Pause taken from Run collection. Continue must now route
    through the same <=3-attempt Pre-check gate any other resume uses."""

    manager = _stopped_manager(tmp_path, monkeypatch)
    manager.restart_pair_state()
    manager.pair_state_machine.enter_run_collection()
    assert manager.pair_state_machine.state is PairState.RUN_COLLECTION
    manager.pause_pair_state()
    assert manager.pair_state_machine.state is PairState.PAUSED

    logged: list[tuple[str, dict]] = []
    real_log = manager._pair_state_session_log

    def _spy_log(entry_type, payload):
        logged.append((entry_type, payload))
        return real_log(entry_type, payload)

    monkeypatch.setattr(manager, "_pair_state_session_log", _spy_log)
    client, runtime, bfm = _client_for(manager, monkeypatch, exclusion_reasons_sequence=[[]])

    resp = client.post(
        "/api/protocols/pair-state/continue",
        json={"hypothesis_name": "aliasing_nyquist_proof", "ack_warning": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pair_state"] == "run_collection"
    assert runtime.calls == 1  # was 0 before the fix
    assert len(body["precheck_probe_log"]) == 1
    precheck_entries = [
        payload for entry_type, payload in logged if entry_type == "pair_state_continue_precheck"
    ]
    assert len(precheck_entries) == 1  # was 0 before the fix (no durable evidence)
