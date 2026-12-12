"""P7b task 3 (T-260 item 2): the remaining polled whole-file reads leave the loop.

* ``GET /api/pre-run/readiness-signature`` (Campaign page and Pre-run poll):
  ``purpose_policy`` (study-state file; signature record with real hardware)
  and ``signature_readiness`` (signature record) now run on a worker thread;
  the purpose holder stays on the loop. (T-352: the old drift advisory was
  removed; ``signature_readiness`` itself judges currency live since PR #664.)
* ``GET /api/protocol/signing-snapshot`` (its follow-up): was kept on the loop
  (fix round, software F1, when snapshot() could write the investigator-validation
  store). It no longer can (a drift is an event in the separate drift log, under its own
  lock), and fix 3 (PM pm385/pm389) builds the display on a worker thread, shared
  (``eeg.page_snapshot``); Sign still rebuilds under the signing lock.
* ``GET /api/pre-run/shared-state``: ``purpose_policy`` now off the loop too
  (P7 moved only the signature read).
* ``GET /api/campaign/status`` while a campaign is PAUSED: the re-arm identity
  (``live_identity``: the signature record twice, the study-configuration
  hash) is read on a worker thread; the orchestrator's state stays on the loop.

Each answer is unchanged.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tests.test_d70_campaign_controls import app_with_paused_campaign  # noqa: F401 (fixture)
from tests.test_p7_polled_reads_off_loop import MAX_LOOP_BLOCK_S, SLOW_READ_S, _measure

pytestmark = pytest.mark.tier1

POLICY = {"eeg_source": "emulator", "quest_source": "emulator", "allowed_purposes": ["rehearsal"],
          "default_purpose": "rehearsal", "selectable": False, "explanation": "test"}


@pytest.fixture()
def app_state(tmp_path, monkeypatch):
    import main

    st = main.state
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    return main.app, st


def _slow(seen: dict, key: str, value):
    def fn(*_args, **_kwargs):
        seen[key] = threading.get_ident()
        time.sleep(SLOW_READ_S)
        return value() if callable(value) else value

    return fn


@pytest.mark.real_prerun_signature_gate
def test_readiness_signature_reads_its_files_off_the_event_loop(app_state, monkeypatch):
    from fastapi.testclient import TestClient

    app, state = app_state
    seen: dict = {}
    readiness = {"purpose": "rehearsal", "complete": True, "reason_code": "pre_run_complete",
                 "signature_id": "sig-p7b"}
    monkeypatch.setattr("eeg.routes_run_page.purpose_policy", _slow(seen, "policy", dict(POLICY)))
    monkeypatch.setattr("eeg.pre_run_readiness.signature_readiness",
                        _slow(seen, "readiness", lambda: dict(readiness)))
    monkeypatch.setattr(
        "eeg.routes_run_page.purpose_holder",
        lambda _state: SimpleNamespace(snapshot=lambda _c, policy: {"purpose": policy["default_purpose"]}),
    )
    with TestClient(app) as client:
        response, block, loop_thread = _measure(client, "/api/pre-run/readiness-signature")
    assert response.status_code == 200, response.text
    # T-352: was ("policy", "readiness", "drift"); the drift advisory is gone, so its read is gone too.
    for key in ("policy", "readiness"):
        assert seen[key] != loop_thread, f"{key} ran on the event-loop thread"
    assert block < MAX_LOOP_BLOCK_S, block
    # T-352: was {**readiness, "drift_detected": {...}}; the answer is now exactly the readiness.
    assert response.json() == readiness


@pytest.mark.real_prerun_signature_gate
def test_readiness_signature_answers_are_unchanged(app_state, monkeypatch):
    from fastapi.testclient import TestClient

    from eeg import pre_run_readiness
    from eeg.routes_run_page import campaign_purpose, purpose_holder
    from eeg.pre_run_readiness import purpose_policy

    app, state = app_state
    monkeypatch.setattr(state.investigator_validation, "latest_protocol_signature", lambda: None)
    with TestClient(app) as client:
        default = client.get("/api/pre-run/readiness-signature")
        chosen = purpose_holder(state).snapshot(campaign_purpose(state), purpose_policy(state))["purpose"]
        expected = pre_run_readiness.signature_readiness(state, chosen)  # T-352: no drift_detected field any more
        assert default.status_code == 200 and default.json() == expected
        unknown = client.get("/api/pre-run/readiness-signature", params={"purpose": "nonsense"})
        assert unknown.status_code == 400
        assert unknown.json() == pre_run_readiness.signature_readiness(state, "nonsense")


@pytest.mark.real_prerun_signature_gate
def test_shared_state_purpose_policy_runs_off_the_event_loop(app_state, monkeypatch):
    from fastapi.testclient import TestClient

    app, state = app_state
    seen: dict = {}
    monkeypatch.setattr("eeg.routes_run_page.purpose_policy", _slow(seen, "policy", dict(POLICY)))
    monkeypatch.setattr(state.investigator_validation, "latest_protocol_signature", lambda: None)
    with TestClient(app) as client:
        response, block, loop_thread = _measure(client, "/api/pre-run/shared-state")
    assert response.status_code == 200, response.text
    assert seen["policy"] != loop_thread
    assert block < MAX_LOOP_BLOCK_S, block
    assert response.json()["purpose"]["purpose"] == "rehearsal"


def test_signing_snapshot_display_is_built_off_the_event_loop(app_state, monkeypatch):
    """fix 3 (PM pm385/pm389): the Protocol page's snapshot is a display, built on a
    worker thread (``display_snapshot``, no signing lock) and served as shared bytes.
    It never writes the investigator-validation store: a drift is an event in the
    separate drift log, which has its own lock. Same answer."""

    from fastapi.testclient import TestClient

    app, state = app_state
    service = getattr(state, "protocol_signing", None)
    if service is None:
        pytest.skip("protocol signing is not wired in this app")
    seen: dict = {}
    snap = {"snapshot_id": "sha256:" + "cd" * 32, "content": {}}

    def recording_snapshot():
        seen["thread"] = threading.get_ident()
        return dict(snap)

    monkeypatch.setattr(service, "display_snapshot", recording_snapshot)
    with TestClient(app) as client:
        response, _block, loop_thread = _measure(client, "/api/protocol/signing-snapshot")
    assert response.status_code == 200, response.text
    assert seen["thread"] != loop_thread, "the display snapshot was built on the event loop"
    assert response.json() == snap


def test_store_writers_from_the_loop_and_a_worker_reader_lose_no_update(tmp_path):
    """The two kinds of access P7b leaves: load-change-saves on the loop thread
    (snapshot's invalidation, supersede) and pure reads on a worker thread
    (readiness, drift advisory). Overlapping them loses no update and a read
    never sees a half-written file (atomic replace)."""

    from eeg.investigator_validation import InvestigatorValidationService

    service = InvestigatorValidationService(tmp_path / "iv")
    errors: list = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                service.load()
                service.latest_protocol_signature()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    worker = threading.Thread(target=reader)
    worker.start()
    try:
        for index in range(40):  # serialized writers, as on the one loop thread
            state = service.load()
            state.setdefault("p7b_marks", []).append(index)
            service._save(state)
    finally:
        stop.set()
        worker.join(10)
    assert errors == []
    assert service.load()["p7b_marks"] == list(range(40))


def test_signing_snapshot_error_is_still_a_409(app_state, monkeypatch):
    from fastapi.testclient import TestClient

    from eeg.protocol_signing import ProtocolSigningError

    app, state = app_state
    service = getattr(state, "protocol_signing", None)
    if service is None:
        pytest.skip("protocol signing is not wired in this app")

    def refuse():
        raise ProtocolSigningError("no protocol text (test)")

    monkeypatch.setattr(service, "display_snapshot", refuse)
    with TestClient(app) as client:
        response = client.get("/api/protocol/signing-snapshot")
    assert response.status_code == 409
    assert response.json() == {"error": "no protocol text (test)"}


def test_paused_campaign_status_reads_the_rearm_identity_off_the_event_loop(app_with_paused_campaign, monkeypatch):
    from tests.test_d70_campaign_controls import IDENTITY

    client, state, orch = app_with_paused_campaign
    seen: dict = {}
    live = {**IDENTITY, "runtime_fingerprint": "fp-other"}
    monkeypatch.setattr(state.campaign_rearm, "live_identity", _slow(seen, "live", lambda: dict(live)))
    with client:
        response, block, loop_thread = _measure(client, "/api/campaign/status")
        body = response.json()
        assert response.status_code == 200, response.text
        assert seen["live"] != loop_thread
        assert block < MAX_LOOP_BLOCK_S, block
        assert body["state"] == "paused"
        # the same refusal as the synchronous read with the same identity
        expected = orch.rearm_resume_refusal(dict(live))
        assert body["rearm_resume_refusal"] == expected
        assert body["rearm_resume_available"] is (expected is None)


def test_paused_campaign_status_identity_error_is_raised_where_it_was(app_with_paused_campaign, monkeypatch):
    client, state, _orch = app_with_paused_campaign

    def broken(_purpose=None):
        raise RuntimeError("identity read failed (test)")

    monkeypatch.setattr(state.campaign_rearm, "live_identity", broken)
    with pytest.raises(RuntimeError, match="identity read failed"):
        state.campaign_rearm.status_fields(("error", RuntimeError("identity read failed (test)")))
    with client:
        # TestClient re-raises server exceptions: the same failure as before (an error, not an answer).
        with pytest.raises(RuntimeError, match="identity read failed"):
            client.get("/api/campaign/status")
