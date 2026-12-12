"""D-57 follow-up: the per-Run signature gate must not strand a running
campaign. With a campaign running and the Pre-run / Protocol pages polling
``GET /api/protocol/signing-snapshot`` (which, since the dead-ends fix of
2026-11-15, logs a drift as an event and never invalidates), benign events
must leave the signature current and the next Run startable; genuine drift
must still refuse with the plain Pre-run message (the gate checks live).

Real ``ProtocolSigningService`` content on the real app state (emulator
sources); the stored signature record and its invalidation writer are
in-memory doubles so nothing is written to ``data/`` or ``.w/``.
"""

from __future__ import annotations

import copy
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.pre_run_readiness import signature_readiness, signature_refusal
from eeg.protocol_signing import ProtocolSigningService

pytestmark = pytest.mark.real_prerun_signature_gate

SUMMARY = {
    "channel_count": 16, "scan_status": "complete",
    "channels": {f"CH{i:02d}": {"z_kohm": 5.0, "status": "GOOD", "railed": False} for i in range(1, 17)},
}


@pytest.fixture()
def live(tmp_path, monkeypatch):
    import main

    st = main.state
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    monkeypatch.setattr(st.bfm, "contact_record_root", tmp_path / "contacts", raising=False)
    monkeypatch.setattr(st.bfm, "connection_identity", "conn-A", raising=False)
    svc = st.protocol_signing
    monkeypatch.setattr(svc, "state", st)
    record = {
        "signature_id": "sig-1", "snapshot_id": "ab" * 32, "name": "Tester",
        "at": "2026-10-10T10:00:00+00:00", "current": True, "invalidation_reason": None,
        "snapshot": {"content": copy.deepcopy(svc.content())},
    }
    invalidations: list[str] = []

    def invalidate(reason, timestamp=None):
        if record["current"]:
            invalidations.append(reason)
            record["current"] = False
            record["invalidation_reason"] = reason
        return dict(record)

    drifts: list[str] = []

    def record_currency(signature_id, *, drifted, reason=None, timestamp=None):
        if drifted and reason not in drifts:
            drifts.append(reason)
        return None

    val = st.investigator_validation
    monkeypatch.setattr(val, "latest_protocol_signature", lambda: record)
    # MINOR-4 (fix664): the store no longer has this writer; the spy is put
    # back on the instance so any code that looked it up again would be caught.
    monkeypatch.setattr(val, "invalidate_protocol_signature", invalidate, raising=False)
    monkeypatch.setattr(val, "record_protocol_signature_currency", record_currency)
    monkeypatch.setattr(val, "protocol_signature_generation", lambda: record["signature_id"])
    # a campaign is running: its purpose is the one being gated
    monkeypatch.setattr(st, "campaign_active_purpose", lambda: "hardware_system_test", raising=False)
    return SimpleNamespace(app=main.app, state=st, svc=svc, record=record, invalidations=invalidations,
                           drifts=drifts, tmp=tmp_path)


def _poll_snapshot(live, n=3):
    with TestClient(live.app) as client:
        for _ in range(n):
            assert client.get("/api/protocol/signing-snapshot").status_code == 200
    return live


def _next_run_allowed(live):
    ready = signature_readiness(live.state, "hardware_system_test")
    assert signature_refusal(live.state, "hardware_system_test", "start") is None, ready
    assert ready["complete"] is True, ready
    assert live.invalidations == [], live.invalidations
    assert live.record["current"] is True


def test_baseline_snapshot_polling_keeps_the_signature_current(live):
    _poll_snapshot(live)
    _next_run_allowed(live)


@pytest.mark.parametrize("phase", ["pre", "post"])
def test_a_d47_boundary_scan_record_does_not_invalidate(live, phase):
    from eeg.operational_qc.contact_record import write_contact_record

    write_contact_record(live.state.bfm, SUMMARY, phase=phase, state=live.state)
    assert any((live.tmp / "contacts" / "conn-A").glob("*.json"))
    _poll_snapshot(live)
    _next_run_allowed(live)


def test_pair_recovery_scan_writes_no_contact_record_and_does_not_invalidate(live, monkeypatch):
    """The recovery probe is run_preflight_impedance('boundary_contact_resolve_probe', ...).
    Finding: it carries phase 'pre' to the progress broadcast only and writes
    NO contact record at all (the only writer is eeg/routes_board.py), so there
    is no record phase to mis-handle."""
    import asyncio

    import eeg.operational_qc.contact_record as contact_record
    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime

    def _no_write(*a, **k):
        raise AssertionError("an automatic/recovery scan must not write a contact record")

    monkeypatch.setattr(contact_record, "write_contact_record", _no_write)

    class Board:
        is_streaming = True
        board = object()
        _impedance_running = False
        is_emulator = True

        async def run_simulated_impedance(self, progress_callback=None):
            return dict(SUMMARY)

    class Ws:
        async def broadcast(self, message):
            return None

    runtime = AppProtocolRuntime(ws_manager=Ws(), quest=None, board_manager=Board(), ack_router=None)
    summary = asyncio.run(runtime.run_preflight_impedance("boundary_contact_resolve_probe", "aliasing_nyquist_proof"))
    assert summary["channel_count"] == 16
    assert not (live.tmp / "contacts").exists()
    _poll_snapshot(live)
    _next_run_allowed(live)


def test_protocol_page_get_routes_do_not_invalidate(live):
    with TestClient(live.app) as client:
        for _ in range(3):
            assert client.get("/api/settings/config").status_code == 200
            assert client.get("/api/protocol/signing-snapshot").status_code == 200
            assert client.get("/api/pre-run/readiness-signature", params={"purpose": "hardware_system_test"}).status_code == 200
            assert client.get("/api/pre-run/shared-state").status_code == 200
    _next_run_allowed(live)


def _restarted_service(live, monkeypatch):
    """A new AppState in a fresh cwd = a server restart from the same checkout
    (same code and config), judged against the SAME stored signature."""
    from eeg.app_runtime import AppState

    monkeypatch.chdir(live.tmp)
    new_state = AppState()
    # Same checkout, same code: pin the boot software identity to the live
    # state's. A fresh AppState re-reads `git status` at construction, so an
    # unrelated tracked-file edit made while a long test run is in flight
    # (a concurrent lane, a doc edit) would otherwise flip
    # tracked_worktree_clean between the two and fail these tests for a
    # reason that has nothing to do with the signature (tier-2 flake, 2026-10-12).
    new_state.backend_boot_identity = live.state.backend_boot_identity
    val = live.state.investigator_validation
    # Register the restore BEFORE the constructor overwrites the attribute, so
    # teardown puts back the ORIGINAL provider, not the restarted service's.
    monkeypatch.setattr(val, "protocol_snapshot_provider", val.protocol_snapshot_provider)
    # fix664: the constructor also rebinds the live currency provider; put the
    # original back too, or later tests on the real app see the restarted one.
    monkeypatch.setattr(val, "protocol_currency_provider", val.protocol_currency_provider)
    return ProtocolSigningService(val, state=new_state)


def _sign_with_both_sources_active(live):
    """Signed content as it would be with the board and headset both active
    (the restarted process has neither selected yet)."""
    signed = live.record["snapshot"]["content"]
    signed["device_provenance"] = {**signed["device_provenance"], "eeg_source": "emulator",
                                   "quest_source": "emulator", "board_identity": "BOARD-1",
                                   "headset_identity": "QUEST-1"}
    signed["device_identity"] = {"board_identity": "BOARD-1", "headset_identity": "QUEST-1"}


def test_restart_before_devices_are_reselected_keeps_the_signature_current(live, monkeypatch):
    """PM ruling (issue #2, 6111992194): live device facts that are ABSENT
    (sources and identities not yet re-selected after a restart) are 'nothing
    to compare'. Page polls do not invalidate; the next Run is admitted."""
    _sign_with_both_sources_active(live)
    service = _restarted_service(live, monkeypatch)
    for _ in range(3):
        assert service.snapshot()["signature_state"]["status"] == "signed"
    assert live.invalidations == []
    _next_run_allowed(live)


def test_after_reselection_of_the_same_devices_the_signature_is_still_current(live, monkeypatch):
    _sign_with_both_sources_active(live)
    signed = live.record["snapshot"]["content"]
    service = _restarted_service(live, monkeypatch)
    monkeypatch.setattr(service, "_device_identity", lambda: dict(signed["device_identity"]))
    original = service._device_provenance
    monkeypatch.setattr(service, "_device_provenance",
                        lambda settling: {**original(settling), **{k: signed["device_provenance"][k] for k in (
                            "eeg_source", "quest_source", "board_identity", "headset_identity")}})
    assert service.snapshot()["signature_state"]["status"] == "signed"
    _next_run_allowed(live)


def test_the_same_board_on_another_port_path_keeps_the_signature_current_at_every_gate(live, monkeypatch):
    """2026-11-15 (human researcher, PM 6903559737): signed with /dev/ttyUSB0, the
    board read live as /dev/ttyUSB1 is the same board -- no drift, every gate passes."""

    from eeg.pre_run_readiness import signature_current_live
    from eeg.routes_arm import live_current_signature

    signed = live.record["snapshot"]["content"]
    signed["device_identity"] = {"board_identity": "/dev/ttyUSB0", "headset_identity": "QUEST-1"}
    signed["device_provenance"] = {**signed["device_provenance"], "eeg_source": "emulator", "quest_source": "emulator",
                                   "board_identity": "/dev/ttyUSB0", "headset_identity": "QUEST-1"}
    monkeypatch.setattr(live.svc, "_device_identity",
                        lambda: {"board_identity": "/dev/ttyUSB1", "headset_identity": "QUEST-1"})
    original = live.svc._device_provenance
    monkeypatch.setattr(live.svc, "_device_provenance", lambda settling: {
        **original(settling), "eeg_source": "emulator", "quest_source": "emulator",
        "board_identity": "/dev/ttyUSB1", "headset_identity": "QUEST-1"})
    _poll_snapshot(live, n=2)
    assert live.drifts == []
    _next_run_allowed(live)
    assert signature_current_live(live.state)["current"] is True
    assert live_current_signature(live.state)["current"] is True
    assert signed["device_identity"]["board_identity"] == "/dev/ttyUSB0"  # recorded as signed


@pytest.mark.parametrize("identity", [
    # 2026-11-15 (PM 6903559737): the board identity (serial port path) is
    # compared by kind only, so the board drift left is an emulator board.
    {"board_identity": "EMULATOR", "headset_identity": "QUEST-1"},
    {"board_identity": "BOARD-1", "headset_identity": "QUEST-2"},
])
def test_a_different_board_or_headset_connected_invalidates_with_the_plain_message(live, monkeypatch, identity):
    _sign_with_both_sources_active(live)
    monkeypatch.setattr(live.svc, "_device_identity", lambda: dict(identity))
    _poll_snapshot(live, n=1)
    assert live.drifts and live.invalidations == [] and live.record["current"] is True
    refusal = signature_refusal(live.state, "hardware_system_test", "start")
    assert refusal is not None and b"open Preparation" in bytes(refusal.body)


def test_a_different_source_kind_present_invalidates(live, monkeypatch):
    _sign_with_both_sources_active(live)
    original = live.svc._device_provenance
    monkeypatch.setattr(live.svc, "_device_provenance",
                        lambda settling: {**original(settling), "eeg_source": "hardware"})
    _poll_snapshot(live, n=1)
    assert live.drifts and live.invalidations == [] and live.record["current"] is True


def test_server_run_from_a_worktree_with_no_commit_invalidates(live, monkeypatch):
    """T-051 / D-67: software identity is always compared; a runtime
    fingerprint that cannot be computed (no commit, git unavailable) is drift."""
    monkeypatch.setattr(live.svc, "_software_identity", lambda: {"commit": None, "tracked_worktree_clean": None})
    _poll_snapshot(live, n=1)
    assert live.drifts and "software runtime fingerprint" in live.drifts[0].lower()
    assert live.invalidations == [] and live.record["current"] is True
    refusal = signature_refusal(live.state, "hardware_system_test", "start")
    assert refusal is not None and b"open Preparation" in bytes(refusal.body)


def test_missing_evidence_identity_is_drift_not_nothing_to_compare(live, monkeypatch):
    # 2026-11-15: the setup contact record is informational (Arm no longer needs one;
    # each Run scans its own contact at Run start), so the evidence item this test
    # uses is the timing verdict, which is still part of the signed currency.
    content = live.record["snapshot"]["content"]
    content["evidence"]["timing_verdict"] = {"evidence_id": "rec-1", "digest": "d" * 64, "verdict": "qualified", "eligible": True}
    _poll_snapshot(live, n=1)  # live has no timing evidence at all
    assert live.drifts and live.invalidations == [] and live.record["current"] is True


def test_contact_evidence_present_or_absent_never_makes_the_signature_stale(live, monkeypatch):
    content = live.record["snapshot"]["content"]
    content["evidence"]["latest_contact"] = {"evidence_id": "rec-1", "digest": "d" * 64, "verdict": "qualified", "passed": True}
    _poll_snapshot(live, n=2)  # live has no contact evidence at all
    assert live.invalidations == []
    assert live.record["current"] is True


@pytest.mark.parametrize("mutate,expect", [
    (lambda svc, mp: mp.setattr("eeg.protocol_signing.study_config_fingerprint", lambda: "sha256:" + "0" * 64), "configuration fingerprint"),
    (lambda svc, mp: mp.setattr(svc, "_software_identity", lambda: {"commit": "b" * 40, "tracked_worktree_clean": True, "runtime_fingerprint": "other-runtime"}), "software identity"),
    (lambda svc, mp: mp.setattr(svc, "_device_identity", lambda: {"board_identity": "EMULATOR", "headset_identity": None}), "board identity"),
    (lambda svc, mp: mp.setattr(svc, "_device_identity", lambda: {"board_identity": None, "headset_identity": "QUEST-2"}), "headset identity"),
])
def test_genuine_drift_still_refuses_with_the_plain_pre_run_message(live, monkeypatch, mutate, expect):
    mutate(live.svc, monkeypatch)
    _poll_snapshot(live, n=1)
    assert live.drifts and live.invalidations == [] and live.record["current"] is True
    reason = live.drifts[0].lower()
    # device identity is also carried in device_provenance, which is compared first
    assert expect in reason or "device sources" in reason, reason
    refusal = signature_refusal(live.state, "hardware_system_test", "start")
    assert refusal is not None and refusal.status_code == 409
    assert b"Preparation not complete" in bytes(refusal.body) and b"open Preparation" in bytes(refusal.body)
