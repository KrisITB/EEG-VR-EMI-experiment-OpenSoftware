"""Between-sittings contact check (``phase=sitting``): a reconnect during a
paused campaign must not void the protocol signature.

Human researcher's call (relayed by the PM, 2026-11-01): after a pause and a
reconnect, the operator re-checks electrode contact with a SITTING check
(``POST /api/impedance?phase=sitting``) instead of a phase-less setup re-test.
The sitting check:

* is accepted only while a campaign is paused, and is bound to that campaign
  (campaign id and sitting number are written into the contact record);
* does NOT void the protocol signature (a phase-less scan and the
  "Record and calculate limits" press still do);
* is never picked up as the signed setup contact record;
* is measured by ``evaluate_contact_record`` unchanged (500 kOhm absolute, 3x
  within-scan max/median; the 2x post/pre rule has no reference scan and is NOT
  applied) -- and, since D-92 was amended (human researcher, 2026-11-17: "it
  should be only information not blocking anything"), the verdict is
  INFORMATION ONLY at Arm: recorded and shown, ``blocking: False``, never a
  refusal of the re-arm;
* leaves ``rearm_resume_refusal`` unchanged: any change in protocol text,
  configuration, runtime fingerprint, headset serial, firmware or Daisy flag
  still refuses.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg import headset_placement as hp
from eeg.operational_qc.contact_record import (
    CONTACT_RECORD_PHASES,
    ContactRecordError,
    evaluate_contact_record,
    find_latest_setup_contact_record,
    write_contact_record,
)

CHANNELS = [f"CH{i:02d}" for i in range(1, 17)]


def _summary(values: dict[str, float | None]) -> dict:
    return {
        "schema_version": "experiment1_impedance_scan_summary.v2",
        "channel_count": len(values),
        "scan_status": "completed",
        "method_id": "cyton_lead_off_v1",
        "channels": {
            label: {
                "compatibility_estimate_kohm": value,
                "evaluable": value is not None,
                "status": "EVALUABLE ESTIMATE" if value is not None else "NOT EVALUABLE",
            }
            for label, value in values.items()
        },
    }


def _full(value: float, **overrides: float) -> dict:
    values = {label: value for label in CHANNELS}
    values.update(overrides)
    return values


class _Board:
    def __init__(self, connection_identity="conn-A", root=None):
        self.connection_identity = connection_identity
        self.connection_generation = 1
        self.serial_port = "/dev/ttyUSB0"
        self.contact_record_root = root

    def configuration_status(self):
        return {
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "firmware_identity": {"identity": "v3.1.2", "status": "established"},
        }


# ----------------------------------------------------------- contact record
@pytest.mark.tier1
def test_sitting_is_a_known_contact_record_phase():
    assert "sitting" in CONTACT_RECORD_PHASES
    assert {"", "pre", "post"} <= CONTACT_RECORD_PHASES


@pytest.mark.tier1
def test_a_sitting_record_needs_a_campaign_id(tmp_path):
    with pytest.raises(ContactRecordError, match="campaign"):
        write_contact_record(_Board(), _summary(_full(20.0)), data_root=tmp_path, phase="sitting")


@pytest.mark.tier1
def test_campaign_id_is_refused_on_a_non_sitting_record(tmp_path):
    with pytest.raises(ContactRecordError, match="sitting"):
        write_contact_record(
            _Board(), _summary(_full(20.0)), data_root=tmp_path, phase=None, campaign_id="camp-1",
        )


@pytest.mark.tier1
def test_sitting_record_carries_campaign_id_and_counts_sittings_across_reconnects(tmp_path):
    first = write_contact_record(
        _Board("conn-A"), _summary(_full(20.0)), data_root=tmp_path, phase="sitting",
        campaign_id="camp-1", timestamp="2026-11-01T10:00:00+00:00",
    )
    # a reconnect: new connection identity, same campaign
    second = write_contact_record(
        _Board("conn-B"), _summary(_full(20.0)), data_root=tmp_path, phase="sitting",
        campaign_id="camp-1", timestamp="2026-11-01T11:00:00+00:00",
    )
    other = write_contact_record(
        _Board("conn-B"), _summary(_full(20.0)), data_root=tmp_path, phase="sitting",
        campaign_id="camp-2", timestamp="2026-11-01T12:00:00+00:00",
    )
    assert (first["phase"], first["campaign_id"], first["sitting_number"]) == ("sitting", "camp-1", 1)
    assert (second["campaign_id"], second["sitting_number"]) == ("camp-1", 2)
    assert (other["campaign_id"], other["sitting_number"]) == ("camp-2", 1)


@pytest.mark.tier1
def test_non_sitting_records_keep_their_exact_shape(tmp_path):
    """A setup / pre / post record gains no new keys (its digest shape is unchanged)."""
    for phase in (None, "pre", "post"):
        record = write_contact_record(
            _Board(f"conn-{phase}"), _summary(_full(20.0)), data_root=tmp_path, phase=phase,
        )
        assert "campaign_id" not in record and "sitting_number" not in record


@pytest.mark.tier1
def test_f_the_signed_setup_record_is_untouched_by_a_sitting_record(tmp_path):
    setup = write_contact_record(
        _Board("conn-A"), _summary(_full(20.0)), data_root=tmp_path, phase=None,
        timestamp="2026-11-01T09:00:00+00:00",
    )
    write_contact_record(
        _Board("conn-A"), _summary(_full(30.0)), data_root=tmp_path, phase="sitting",
        campaign_id="camp-1", timestamp="2026-11-01T10:00:00+00:00",
    )
    found = find_latest_setup_contact_record("conn-A", data_root=tmp_path)
    assert found["record_digest"] == setup["record_digest"]
    # the setup record file on disk is byte-for-byte what was written
    (setup_path,) = (tmp_path / "conn-A").glob("2026-11-01T090000*.json")
    assert json.loads(setup_path.read_text()) == setup


@pytest.mark.tier1
def test_a_sitting_record_is_judged_by_the_unchanged_single_scan_rules(tmp_path):
    record = write_contact_record(
        _Board(), _summary(_full(20.0)), data_root=tmp_path, phase="sitting", campaign_id="camp-1",
    )
    verdict = evaluate_contact_record(record)
    assert verdict["passed"] is True, verdict["failures"]
    policy = verdict["policy"]
    assert policy["absolute_max_kohm"] == 500.0
    assert policy["within_scan_max_to_median_ratio"] == 3.0
    # 2x post/pre: no reference scan for a sitting check -> not applied (and not invented)
    assert policy["pair_checked"] is False
    assert all(f["rule"] != "no_passing_pre_scan" for f in verdict["failures"])


# --------------------------------------------------------------- Arm step 7
def _armed_board(tmp_path, connection_identity="conn-B"):
    from eeg.board import BrainFlowManager
    from emulators.openbci import SyntheticOpenBCIBoard

    manager = BrainFlowManager()
    manager.board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=1)
    manager.source_mode = "emulator"
    manager.is_streaming = True
    manager._physical_streaming = True
    manager._stream_loss_watchdog_suspended = False
    manager.stream_loss_detected = False
    manager.connection_identity = connection_identity
    manager.connection_generation = 1
    manager.contact_record_root = tmp_path / "contacts"
    return manager


@pytest.mark.tier1
def test_step7_passes_a_passing_sitting_check_for_the_paused_campaign(tmp_path):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(bfm, _summary(_full(20.0)), phase="sitting", campaign_id="camp-1")
    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id="camp-1")
    assert contact["passed"] is True, contact["message"]
    assert contact["detail"]["record_phase"] == "sitting"
    assert contact["detail"]["record_campaign_id"] == "camp-1"
    assert contact["detail"]["policy"]["pair_checked"] is False
    assert "2x post/pre" in contact["message"] and "not applied" in contact["message"]


# The STRICT measurement (contact_required=True) still fails and names the channels; it is
# shown, never used to block a re-arm (see the information-only successor of the Arm test below).
@pytest.mark.tier1
def test_b_a_failing_sitting_check_blocks_and_names_the_channels(tmp_path):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(
        bfm, _summary(_full(20.0, CH03=612.4, CH09=75.0)), phase="sitting", campaign_id="camp-1",
    )
    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id="camp-1")
    assert contact["passed"] is False
    assert contact["detail"]["contact_status"] == "out_of_policy"
    assert contact["detail"]["failed_channels"] == ["CH03", "CH09"]
    assert "CH03 612.4 kOhm is over the 500 kOhm absolute limit" in contact["message"]
    assert "CH09 75.0 kOhm is 3.75x the scan median 20.0 kOhm (limit 3x)" in contact["message"]


@pytest.mark.tier1
@pytest.mark.parametrize("paused", [None, "camp-other"])
def test_step7_refuses_a_sitting_record_outside_its_own_paused_campaign(tmp_path, paused):
    from eeg.eeg_preflight import _contact_qualification_check

    bfm = _armed_board(tmp_path)
    write_contact_record(bfm, _summary(_full(20.0)), phase="sitting", campaign_id="camp-1")
    contact = _contact_qualification_check(bfm, "emulator", paused_campaign_id=paused)
    assert contact["passed"] is False
    assert contact["detail"]["contact_status"] == "sitting_record_not_applicable"
    assert "camp-1" in contact["message"]


# ------------------------------------------------------------ the route
class _Ws:
    async def broadcast(self, message):
        return None


def _route_harness(tmp_path, *, paused_campaign_id):
    import eeg.routes_board as routes_board

    bfm = _armed_board(tmp_path)

    async def scan(*, progress_callback=None, channel=None, **_kw):
        return _summary(_full(20.0))

    bfm.run_simulated_impedance = scan
    scheduled: list = []
    baselines: list = []
    protocols = SimpleNamespace(
        active_run=None,
        record_impedance_baseline=lambda *a, **k: baselines.append(a) or {},
    )
    state = SimpleNamespace(
        campaign_rearm=SimpleNamespace(paused_campaign_id=lambda: paused_campaign_id),
        protocols=protocols,
        operator_gate=SimpleNamespace(status=lambda: {}),
        create_background_task=lambda coro, name: scheduled.append(coro),
    )
    app = FastAPI()
    routes_board.register_board_routes(app, state, bfm, _Ws())
    endpoints = {route.path: route.endpoint for route in app.routes if hasattr(route, "endpoint")}
    return SimpleNamespace(bfm=bfm, state=state, scheduled=scheduled, baselines=baselines, endpoints=endpoints)


def _records(tmp_path):
    return sorted((tmp_path / "contacts").rglob("*.json")) if (tmp_path / "contacts").exists() else []


@pytest.mark.tier1
def test_e_sitting_phase_is_refused_when_no_campaign_is_paused(tmp_path):
    h = _route_harness(tmp_path, paused_campaign_id=None)
    response = asyncio.run(h.endpoints["/api/impedance"](phase="sitting", operator_notes=None))
    assert response.status_code == 409
    body = json.loads(response.body)
    assert body["reason_code"] == "sitting_check_requires_paused_campaign"
    assert h.scheduled == [] and _records(tmp_path) == []


@pytest.mark.tier1
def test_sitting_scan_while_paused_writes_a_campaign_bound_record_and_no_baseline(tmp_path):
    h = _route_harness(tmp_path, paused_campaign_id="camp-1")
    response = asyncio.run(h.endpoints["/api/impedance"](phase="sitting", operator_notes=None))
    assert response["status"] == "started", response
    assert len(h.scheduled) == 1
    asyncio.run(h.scheduled[0])
    (path,) = _records(tmp_path)
    record = json.loads(path.read_text())
    assert (record["phase"], record["campaign_id"], record["sitting_number"]) == ("sitting", "camp-1", 1)
    assert h.baselines == [], "a sitting check is not a D-47 Run-boundary baseline"


@pytest.mark.tier1
def test_single_channel_sitting_scan_is_refused(tmp_path):
    h = _route_harness(tmp_path, paused_campaign_id="camp-1")
    response = asyncio.run(
        h.endpoints["/api/impedance/{channel}"](channel=1, phase="sitting", operator_notes=None)
    )
    assert response.status_code == 400
    assert h.scheduled == []


# ------------------------------------------------------- middleware rule
@pytest.mark.tier1
def test_d_no_scan_or_limits_press_voids_the_signature_any_more():
    """Dead-ends fix 2026-11-15 (OF-05 reopened and closed differently on
    PM comment 6899289990 (issue #588, 2026-11-15 18:40Z) relaying the human
    researcher's words 'all these needs to be fixed tonight' (dead-end list,
    ~02:40Z 15 Nov)): the setup-retest middleware is gone, so no scan (phase-less, sitting or
    boundary) and no limits press voids the signature before its route runs."""
    import eeg.routes_settings as routes_settings

    assert not hasattr(routes_settings, "_setup_retest_invalidation_reason")
    assert not hasattr(routes_settings, "invalidate_protocol_signature_for_setup_retest")


# ----------------------------------------- end to end on the real app state
class _Executor:
    def __init__(self) -> None:
        self.executed: list[int] = []
        self.pair = "pre_check"

    def invalidate_boundary(self, reason):
        return None

    async def execute_run(self, run_index, campaign):
        self.executed.append(run_index)
        return {"status": "completed", "run_id": f"run-{run_index:02d}"}

    def boundary_block(self):
        return None

    def last_boundary_verdict(self):
        return None

    def pair_state(self):
        return self.pair

    async def resume_pair_state(self):
        return {}

    async def restart_pair_state(self):
        return {}

    async def abort_current(self, reason):
        return None

    async def release_between_runs(self):
        return None


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    """Real app state, emulator board; signature record and its invalidation
    writer are in-memory doubles (as in ``test_prerun_signature_stability``);
    a hardware-system-test campaign is paused after Run 2."""
    import main

    st = main.state
    bfm = st.bfm
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    monkeypatch.setattr(bfm, "contact_record_root", tmp_path / "contacts", raising=False)
    monkeypatch.setattr(bfm, "connection_identity", "conn-A", raising=False)
    monkeypatch.setattr(bfm, "source_mode", "emulator", raising=False)
    monkeypatch.setattr(bfm, "is_streaming", False, raising=False)
    monkeypatch.setattr(bfm, "board", None, raising=False)

    # The setup contact check taken before signing (phase-less).
    setup = write_contact_record(bfm, _summary(_full(20.0)), phase=None, state=st,
                                 timestamp="2026-11-01T09:00:00+00:00")

    svc = st.protocol_signing
    monkeypatch.setattr(svc, "state", st)
    record = {
        "signature_id": "sig-1", "snapshot_id": "ab" * 32, "name": "Tester",
        "at": "2026-11-01T09:05:00+00:00", "current": True, "invalidation_reason": None,
        "snapshot": {"content": copy.deepcopy(svc.content())},
    }
    assert record["snapshot"]["content"]["evidence"]["latest_contact"]["digest"] == setup["record_digest"]
    invalidations: list[str] = []

    def invalidate(reason, timestamp=None):
        if record["current"]:
            invalidations.append(reason)
            record["current"] = False
            record["invalidation_reason"] = reason
        return dict(record)

    val = st.investigator_validation
    monkeypatch.setattr(val, "latest_protocol_signature", lambda: record)
    # MINOR-4 (fix664): the store no longer has this writer; the spy is put
    # back on the instance so any code that looked it up again would be caught.
    monkeypatch.setattr(val, "invalidate_protocol_signature", invalidate, raising=False)
    monkeypatch.setattr(val, "protocol_signature_generation", lambda: record["signature_id"])
    monkeypatch.setattr(st, "campaign_active_purpose", lambda: "hardware_system_test", raising=False)

    hook = st.campaign_rearm
    orch = hook.orchestrator()
    saved = (orch._executor, orch._path, orch._state, orch._task, orch._confirmation_count)
    orch._executor = _Executor()
    orch._path = tmp_path / "campaign_state.json"
    frozen = hook.live_identity("hardware_system_test")
    assert frozen["signature_id"] == "sig-1"
    campaign = orch._idle_state()
    campaign.update(
        state="paused", purpose="hardware_system_test", run_count=4, completed_runs=2,
        run_ids=["run-01", "run-02"], pause_reason_code=PAUSE_CODE, human_pause_reason="x",
        next_action="resume", frozen_identity=dict(frozen), campaign_id="camp-sit",
    )
    orch._state = campaign
    orch._task = None
    orch._persist()
    orch._confirmation_count = lambda cid: hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, cid)
    hp.save_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, hp.build_confirmation("Dr Example", "camp-sit"))

    yield SimpleNamespace(app=main.app, state=st, bfm=bfm, orch=orch, hook=hook, record=record,
                          invalidations=invalidations, setup=setup, frozen=frozen, tmp=tmp_path)

    orch._executor, orch._path, orch._state, orch._task, orch._confirmation_count = saved
    st.arm_manifest_store.clear_for_restart()


PAUSE_CODE = "operator_pause_after_pair"


def _reconnect_and_stream(rig, monkeypatch, *, values):
    from emulators.openbci import SyntheticOpenBCIBoard

    monkeypatch.setattr(rig.bfm, "connection_identity", "conn-B", raising=False)
    monkeypatch.setattr(rig.bfm, "is_streaming", True, raising=False)
    monkeypatch.setattr(rig.bfm, "board", SyntheticOpenBCIBoard(sd_root=rig.tmp / "sd", seed=1), raising=False)
    assert rig.bfm.is_emulator

    async def scan(*, progress_callback=None, channel=None, **_kw):
        return _summary(values)

    monkeypatch.setattr(rig.bfm, "run_simulated_impedance", scan, raising=False)


def _sitting_scan(client, rig):
    resp = client.post("/api/impedance", params={"phase": "sitting"})
    assert resp.status_code == 200, resp.text
    deadline = time.monotonic() + 10
    directory = rig.tmp / "contacts" / "conn-B"
    while time.monotonic() < deadline:
        files = list(directory.glob("*.json")) if directory.exists() else []
        if files and not rig.bfm._impedance_running:
            return json.loads(files[0].read_text())
        time.sleep(0.05)
    raise AssertionError("the sitting scan wrote no contact record within 10 s")


def _arm_through_step7(monkeypatch, rig):
    """Arm's own attempt is faked except for step 7's real contact evaluator,
    called the way ``attempt_arm`` calls it (the same lookup kwargs and, since PR #661,
    ``contact_required=False``: OLD -> SUCCESSOR, the strict mode this stand-in used is
    no longer what the real Arm uses)."""
    import eeg.routes_arm as ra
    from eeg.eeg_preflight import _contact_qualification_check
    from eeg.routes_pre_run import boundary_contact_lookup_kwargs

    seen: list[dict] = []

    def attempt(st, bfm, payload=None, **_k):
        contact = _contact_qualification_check(
            bfm, "emulator", investigator_validation=st.investigator_validation,
            contact_required=False,
            **boundary_contact_lookup_kwargs(st, bfm),
        )
        seen.append(contact)
        if not contact["passed"]:
            return 409, {"error": contact["message"]}
        st.arm_manifest_store._manifest = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
        return 200, {"state": "armed"}

    monkeypatch.setattr(ra, "attempt_arm", attempt)
    return seen


@pytest.mark.real_prerun_signature_gate
def test_a_pause_reconnect_sitting_check_rearm_resumes_the_same_campaign(rig, monkeypatch):
    _reconnect_and_stream(rig, monkeypatch, values=_full(20.0))
    seen = _arm_through_step7(monkeypatch, rig)
    with TestClient(rig.app) as client:
        sitting = _sitting_scan(client, rig)
        assert (sitting["campaign_id"], sitting["sitting_number"]) == ("camp-sit", 1)
        # the signature stays current through page polls after the sitting check
        for _ in range(2):
            assert client.get("/api/protocol/signing-snapshot").status_code == 200
        assert rig.invalidations == [] and rig.record["current"] is True
        # (f) the signed setup contact record is still the one signing reads
        assert rig.state.protocol_signing._contact_evidence()["digest"] == rig.setup["record_digest"]

        resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
        assert resp.status_code == 200, resp.text
        assert seen and seen[-1]["passed"] is True
        assert seen[-1]["detail"]["record_phase"] == "sitting"
        assert resp.json()["campaign_resume"]["resumed"] is True, resp.json()
        deadline = time.monotonic() + 10
        while rig.orch.status()["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
    status = rig.orch.status()
    assert status["campaign_id"] == "camp-sit"
    assert status["run_ids"][:2] == ["run-01", "run-02"]
    assert rig.orch._executor.executed[0] == 3  # continued from the last completed Run
    assert rig.record["signature_id"] == "sig-1" and rig.record["current"] is True
    assert rig.invalidations == []


# OLD -> SUCCESSOR (D-92 amended, human researcher 2026-11-17, via the PM: "it should be only
# information not blocking anything. pre-run test will validate contacts, and even if they are
# above 2x from previous pair it doesn't really matter at this stage imho"). Old:
# test_b_a_failing_sitting_check_blocks_rearm_and_names_the_channels (409, campaign paused).
# Successor: the re-arm passes, the campaign resumes, and the failing check is shown as
# information only (CH05 named, blocking False).
@pytest.mark.real_prerun_signature_gate
def test_b_a_failing_sitting_check_is_information_only_and_the_rearm_resumes(rig, monkeypatch):
    from eeg import campaign_auto_retry as car

    _reconnect_and_stream(rig, monkeypatch, values=_full(20.0, CH05=640.0))
    seen = _arm_through_step7(monkeypatch, rig)
    with TestClient(rig.app) as client:
        _sitting_scan(client, rig)
        resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["campaign_resume"]["resumed"] is True, resp.json()
        deadline = time.monotonic() + 10
        while rig.orch.status()["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
    contact = seen[-1]
    assert contact["passed"] is True and contact["detail"]["blocking"] is False
    assert "CH05 640.0 kOhm is over the 500 kOhm absolute limit" in contact["detail"]["advisory_verdict"]["message"]
    assert car.SITTING_CHECK_INFORMATION_ONLY_TEXT in contact["message"]
    assert rig.record["current"] is True


@pytest.mark.real_prerun_signature_gate
@pytest.mark.parametrize("key,value", [
    ("config_fingerprint", "sha256:changed-config"),
    ("runtime_fingerprint", "changed-runtime"),
    ("headset_serial", "QUEST-OTHER"),
    ("board_firmware_version", "v9.9.9"),
    ("board_has_daisy", False),
])
def test_c_each_changed_binding_still_refuses_after_a_passing_sitting_check(rig, monkeypatch, key, value):
    _reconnect_and_stream(rig, monkeypatch, values=_full(20.0))
    seen = _arm_through_step7(monkeypatch, rig)
    changed = {**rig.frozen, key: value}
    monkeypatch.setattr(rig.hook, "live_identity", lambda purpose=None: dict(changed))
    with TestClient(rig.app) as client:
        _sitting_scan(client, rig)
        resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "rearm_resume_refused"
    assert seen == [], "a refused re-arm spends no Arm attempt"
    assert rig.orch.status()["state"] == "paused"


@pytest.mark.real_prerun_signature_gate
@pytest.mark.parametrize("path,params", [
    ("/api/impedance", {}),
    ("/api/pre-run/hardware-system-test/qc-thresholds", {}),
])
def test_d_phase_less_scan_or_limits_press_no_longer_voids_and_rearm_is_not_refused_on_the_signature(
    rig, monkeypatch, path, params
):
    """Dead-ends fix 2026-11-15 (OF-05 reopened and closed differently on
    PM comment 6899289990 (issue #588, 2026-11-15 18:40Z) relaying the human
    researcher's words 'all these needs to be fixed tonight' (dead-end list,
    ~02:40Z 15 Nov)): a phase-less scan ("Check All") or a
    limits press on a paused campaign leaves the signature current, so Re-arm
    is never refused for "signed protocol has changed"."""
    _arm_through_step7(monkeypatch, rig)
    with TestClient(rig.app) as client:
        client.post(path, params=params)
        assert rig.invalidations == [] and rig.record["current"] is True
        resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert "signed protocol" not in resp.text, resp.text
    # QA M3 (fix664): not refused by the Pre-run signature gate either, and the
    # signature is still current judged LIVE after the press.
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    assert body.get("reason_code") not in {
        "pre_run_signature_not_current", "pre_run_not_signed", "pre_run_signature_unavailable"}, resp.text
    assert "Preparation not complete" not in resp.text, resp.text
    from eeg.pre_run_readiness import signature_current_live

    assert signature_current_live(rig.state)["current"] is True, signature_current_live(rig.state)
    assert rig.record["signature_id"] == "sig-1" and rig.record["current"] is True
