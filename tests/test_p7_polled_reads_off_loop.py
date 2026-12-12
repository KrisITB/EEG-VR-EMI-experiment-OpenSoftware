"""P7 item 5 (B), T-244: polled handlers read their files off the event loop.

Two handlers the pages poll, also while a Run records, read whole JSON files
synchronously on the server's event loop:

* ``GET /api/pre-run/shared-state`` (three views, every 5 s): ``signature_readiness``
  parses the whole investigator-validation record (``latest_protocol_signature``
  -> ``load()``), which grows with every protocol signing.
* ``GET /api/headset-placement/confirmation`` (Campaign page, every 10 s): ``load_for_campaign``
  globs the campaign's confirmation directory and parses every entry file.

Both reads now run on a worker thread; what the handlers return is unchanged.
The reads next to them (purpose holder and ``purpose_policy``, Arm manifest store,
orchestrator state) stay on the loop thread, as in T-245; ``purpose_policy`` still
reads the study-state file there (ledger row).
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.tier1

SLOW_READ_S = 0.6
MAX_LOOP_BLOCK_S = 0.25


async def _loop_thread_ident() -> int:
    return threading.get_ident()


def _measure(client, path: str) -> tuple[object, float, int]:
    """GET ``path`` while a probe ticks on the app's own loop; (response, max block, loop thread)."""

    import asyncio

    samples: list[float] = []
    stop = threading.Event()

    async def probe() -> None:
        while not stop.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            samples.append(time.perf_counter() - t0 - 0.01)

    future = client.portal.start_task_soon(probe)
    time.sleep(0.05)
    response = client.get(path)
    time.sleep(0.05)
    stop.set()
    future.result(timeout=10)
    return response, max(samples, default=0.0), client.portal.call(_loop_thread_ident)


# ------------------------------------------------------------------ /api/pre-run/shared-state


@pytest.fixture()
def app_state(tmp_path, monkeypatch):
    import main

    st = main.state
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    return main.app, st


@pytest.mark.real_prerun_signature_gate
def test_shared_state_reads_the_signature_record_off_the_event_loop(app_state, monkeypatch):
    app, state = app_state
    seen: dict = {}
    signature = {
        "snapshot_id": "sha256:" + "ab" * 32, "signature_id": "sig-p7", "at": "2026-11-10T00:00:00+00:00",
        "name": "Test Signer", "current": True,
    }

    def slow_latest():
        seen["thread"] = threading.get_ident()
        time.sleep(SLOW_READ_S)  # stand-in for parsing a large signature record
        return dict(signature)

    monkeypatch.setattr(state.investigator_validation, "latest_protocol_signature", slow_latest)
    # Dead-ends fix 2026-11-15: the readiness also checks currency live; the
    # seeded record has no content, so the live check is stood in to agree.
    # QA M1 (fix664): the stand-in is slow and records its thread like the
    # record read, so a live check moved onto the event loop fails this test.
    def slow_currency():
        seen["currency_thread"] = threading.get_ident()
        time.sleep(SLOW_READ_S)  # stand-in for building the full signing content
        return {"status": "signed", "signature_id": "sig-p7"}

    monkeypatch.setattr(state.protocol_signing, "currency", slow_currency, raising=False)
    held = {"purpose": "rehearsal", "source": "operator"}
    monkeypatch.setattr(
        "eeg.routes_run_page.purpose_holder",
        lambda _state: SimpleNamespace(snapshot=lambda *_a, **_k: dict(held)),
    )
    with TestClient(app) as client:
        response, block, loop_thread = _measure(client, "/api/pre-run/shared-state")
    assert response.status_code == 200, response.text
    body = response.json()
    assert "thread" in seen, body
    assert seen["thread"] != loop_thread, "the signature record was read on the event-loop thread"
    assert "currency_thread" in seen, body
    assert seen["currency_thread"] != loop_thread, "the live currency check ran on the event-loop thread"
    assert block < MAX_LOOP_BLOCK_S, block
    # the same answer as before: the readiness result for the held purpose
    readiness = body["readiness_signature"]
    assert body["purpose"] == held
    assert readiness["purpose"] == "rehearsal" and readiness["complete"] is True, readiness
    assert readiness["signature_id"] == "sig-p7"
    # P22: + read-only build identity; pm224: + tv_mode
    # pm406 item 2: + display-only card file name prediction
    assert set(body) == {"purpose", "readiness_signature", "arm", "build", "tv_mode", "card_file_prediction"}


@pytest.mark.real_prerun_signature_gate
def test_shared_state_answer_is_unchanged_by_the_off_loop_read(app_state, monkeypatch):
    from eeg import pre_run_readiness
    from eeg.routes_run_page import campaign_purpose, purpose_holder
    from eeg.pre_run_readiness import purpose_policy

    app, state = app_state
    monkeypatch.setattr(state.investigator_validation, "latest_protocol_signature", lambda: None)
    with TestClient(app) as client:
        body = client.get("/api/pre-run/shared-state").json()
        purpose = purpose_holder(state).snapshot(campaign_purpose(state), purpose_policy(state))
        assert body["readiness_signature"] == pre_run_readiness.signature_readiness(state, purpose["purpose"])
        assert body["purpose"] == purpose


# ------------------------------------------------------------------ /api/headset-placement/confirmation


def test_placement_confirmation_reads_its_files_off_the_event_loop(tmp_path, monkeypatch):
    from eeg.routes_headset_placement import register_headset_placement_routes

    seen: dict = {}
    record = {"campaign_id": "camp-p7", "name": "Dr Example", "confirmation_id": "c-1"}

    def slow_load(data_root, context_id, campaign_id):
        seen["thread"] = threading.get_ident()
        seen["args"] = (data_root, context_id, campaign_id)
        time.sleep(SLOW_READ_S)  # stand-in for glob + parse of every entry file
        return dict(record)

    orch = SimpleNamespace(confirmation_state=lambda: {
        "campaign_state": "running", "campaign_id": "camp-p7", "confirmed_for_next_start": None,
    })
    state = SimpleNamespace(
        attempt_registry=SimpleNamespace(data_root=tmp_path),
        campaign_rearm=SimpleNamespace(orchestrator=lambda: orch),
    )
    monkeypatch.setattr("eeg.routes_headset_placement._held_purpose", lambda _state: "hardware_system_test")
    monkeypatch.setattr("eeg.routes_headset_placement.load_for_campaign", slow_load)
    app = FastAPI()
    register_headset_placement_routes(app, state)
    with TestClient(app) as client:
        response, block, loop_thread = _measure(client, "/api/headset-placement/confirmation")
    assert response.status_code == 200, response.text
    body = response.json()
    assert seen["thread"] != loop_thread, "the confirmation files were read on the event-loop thread"
    assert block < MAX_LOOP_BLOCK_S, block
    assert body["last_confirmation"] == record and body["applicable"] is True
    assert body["campaign_id"] == "camp-p7" and body["campaign_state"] == "running"
    from eeg.headset_placement import LIVE_CAMPAIGN_CONTEXT

    assert seen["args"] == (tmp_path, LIVE_CAMPAIGN_CONTEXT, "camp-p7")


def test_placement_confirmation_unreadable_newest_still_reads_as_not_recorded(tmp_path, monkeypatch):
    from eeg.headset_placement import HeadsetPlacementInvalid
    from eeg.routes_headset_placement import register_headset_placement_routes

    def unreadable(*_args):
        raise HeadsetPlacementInvalid("unreadable")

    orch = SimpleNamespace(confirmation_state=lambda: {
        "campaign_state": "running", "campaign_id": "camp-p7", "confirmed_for_next_start": None,
    })
    state = SimpleNamespace(
        attempt_registry=SimpleNamespace(data_root=tmp_path),
        campaign_rearm=SimpleNamespace(orchestrator=lambda: orch),
    )
    monkeypatch.setattr("eeg.routes_headset_placement._held_purpose", lambda _state: "hardware_system_test")
    monkeypatch.setattr("eeg.routes_headset_placement.load_for_campaign", unreadable)
    app = FastAPI()
    register_headset_placement_routes(app, state)
    with TestClient(app) as client:
        body = client.get("/api/headset-placement/confirmation").json()
    assert body["last_confirmation"] is None and body["applicable"] is True
