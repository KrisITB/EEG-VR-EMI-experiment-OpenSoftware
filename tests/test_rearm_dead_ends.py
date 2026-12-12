"""Dead ends on the Re-arm path of a paused campaign (fix/dead-ends-20261115, Lane B).

* Row 3 (design review): Re-arm compares the signed CONTENT (the currency view of
  the signed snapshot), not the ``signature_id``. The frozen signature's content is
  looked up by id in the stored signature history, so a campaign started before
  this change resumes too. A frozen signature that cannot be found refuses.
* Row 9 (design review; PM ruling): each Re-arm of a paused campaign refills the
  3-press Arm budget (``state.arm_attempt_budget`` only). Plain Arm keeps the cap.
  Nothing else is reset: not the pair-state pre-check counter, not the automatic-
  retry counters, not the fresh placement confirmation, not the Main code-change
  block, not the never-retry rule for a contact check that names channels.
* Audit rows 10 and 12: refusal TEXT at the Re-arm layer only (no gate changes).
* Audit row 5 (decision "B", 2026-11-15): Arm no longer refuses for the headset
  response check record, so the row-5 text-only rewrite is gone; a paused Re-arm
  goes on past a missing record.
* ``POST /api/arm/restart`` is refused while a campaign is running.

Emulators and doubles only: no board, no headset, no port 8000. The route tests go
through the real app with the Arm attempt faked (the Arm sequence has its own tests).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eeg import headset_placement as hp
from eeg.campaign import CampaignOrchestrator

pytestmark = pytest.mark.tier1

IDENTITY = {
    "purpose": "hardware_system_test",
    "methodology_digest": "sha256:meth",
    "signature_id": "sig-1",
    "runtime_fingerprint": "fp-1",
    "config_fingerprint": "cfg-1",
    "headset_serial": "QUEST-1",
    "board_firmware_version": "v3.1.2",
    "board_has_daisy": True,
}

END = "End this campaign"


class FakeExecutor:
    def __init__(self) -> None:
        self.block = None
        self.pair = "pre_check"
        self.outcomes: dict[int, dict] = {}

    def invalidate_boundary(self, reason):
        return None

    async def execute_run(self, run_index, campaign):
        return self.outcomes.get(run_index, {"status": "completed", "run_id": f"run-{run_index:02d}"})

    def boundary_block(self):
        return self.block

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


def _content(**overrides):
    """A signed snapshot's content, shaped like ``ProtocolSigningService.content()``."""
    content = {
        "protocol_identity": {
            "software": {"runtime_fingerprint": "fp-1", "commit": "aaaa"},
            "methodology": {"version": "v1.0", "digest": "sha256:meth"},
        },
        "evidence": {
            "quality_limits": {"record_id": "ql-1", "digest": "sha256:ql"},
            "latest_contact": {"record_id": "contact-1"},
        },
        "study_config": {"fingerprint": "cfg-1"},
    }
    for key, value in overrides.items():
        content[key] = value
    return content


def _record(signature_id, content, *, current=False):
    return {
        "signature_id": signature_id,
        "snapshot_id": f"snap-{signature_id}",
        "snapshot": {"snapshot_id": f"snap-{signature_id}", "content": content},
        "name": "Dr Example",
        "current": current,
    }


class FakeSignatureStore:
    def __init__(self, records):
        self.records = list(records)

    def load(self):
        return {"protocol_signatures": [dict(r) for r in self.records]}


async def _paused(tmp_path, **kwargs):
    executor = FakeExecutor()
    executor.outcomes[3] = {"status": "aborted", "run_id": "run-03", "reason_code": "x", "reason": "x"}
    campaign = CampaignOrchestrator(tmp_path, executor, **kwargs)
    await campaign.start(purpose="hardware_system_test", run_count=4, frozen_identity=dict(IDENTITY))
    paused = await campaign.wait()
    assert paused["state"] == "paused"
    return campaign


# ------------------------------------------------------------------ row 3: content digest
def test_signed_content_digest_ignores_what_currency_ignores():
    from eeg.rearm_signature import signed_content_digest

    base = _content()
    same = _content(
        protocol_identity={
            "software": {"runtime_fingerprint": "fp-1", "commit": "bbbb"},
            "methodology": {"version": "v1.0", "digest": "sha256:other"},
        },
        evidence={"quality_limits": {"record_id": "ql-1", "digest": "sha256:ql"}, "latest_contact": None},
    )
    changed = _content(evidence={"quality_limits": {"record_id": "ql-2", "digest": "sha256:ql2"}})
    assert signed_content_digest(base) == signed_content_digest(same)
    assert signed_content_digest(base) != signed_content_digest(changed)
    assert signed_content_digest({}) is None and signed_content_digest(None) is None


def test_rearm_accepts_resign_with_identical_content_on_same_runtime(tmp_path):
    digests = {"sig-1": "sha256:d1", "sig-2": "sha256:d1"}

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get)
        return campaign.rearm_resume_refusal({**IDENTITY, "signature_id": "sig-2"})

    assert asyncio.run(scenario()) is None


def test_rearm_refuses_resign_with_changed_content(tmp_path):
    digests = {"sig-1": "sha256:d1", "sig-2": "sha256:d2"}

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get)
        return campaign.rearm_resume_refusal({**IDENTITY, "signature_id": "sig-2"})

    refusal = asyncio.run(scenario())
    assert refusal and "signed protocol" in refusal and END in refusal


def test_rearm_refuses_when_frozen_signature_record_missing(tmp_path):
    digests = {"sig-2": "sha256:d1"}

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get)
        return campaign.rearm_resume_refusal({**IDENTITY, "signature_id": "sig-2"})

    refusal = asyncio.run(scenario())
    assert refusal and "signed protocol" in refusal and "signature history" in refusal and END in refusal


def test_rearm_refuses_when_no_current_signature(tmp_path):
    digests = {"sig-1": "sha256:d1"}

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get)
        return campaign.rearm_resume_refusal({**IDENTITY, "signature_id": None})

    refusal = asyncio.run(scenario())
    # NIT-4 (fix664): still refused, now with the live-drift text (Re-arm again or End).
    assert refusal and "protocol signature is not current" in refusal and END in refusal


def test_rearm_lookup_that_raises_refuses(tmp_path):
    def boom(_sid):
        raise OSError("store unreadable")

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=boom)
        return campaign.rearm_resume_refusal({**IDENTITY, "signature_id": "sig-2"})

    refusal = asyncio.run(scenario())
    assert refusal and "signed protocol" in refusal and END in refusal


def test_rearm_still_refuses_other_changes_with_identical_signed_content(tmp_path):
    digests = {"sig-1": "sha256:d1", "sig-2": "sha256:d1"}

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get)
        return [
            campaign.rearm_resume_refusal({**IDENTITY, "signature_id": "sig-2", key: "changed"})
            for key in ("purpose", "config_fingerprint")
        ]

    for refusal in asyncio.run(scenario()):
        assert refusal and END in refusal


RESIGN_TEXT = "re-signed with identical content: signature sig-2 accepted for campaign {cid} at Resume"  # Phase 7 step (a) (old -> successor): "at Re-arm"


def _resume_with(tmp_path, live, digests):
    """Pause, then continue with ``live`` as the passing Arm's identity; returns
    (campaign, recorded events)."""
    events: list[dict] = []

    def recorder(signature_id, *, campaign_id, frozen_signature_id=None, timestamp=None):
        events.append({"signature_id": signature_id, "campaign_id": campaign_id,
                       "frozen_signature_id": frozen_signature_id})

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest=digests.get, resign_recorder=recorder)
        assert campaign.rearm_resume_refusal(live) is None
        await campaign.continue_after_arm(operator_identity="Dr Example", live_identity=live)
        await campaign.wait()
        return campaign

    return asyncio.run(scenario()), events


def test_rearm_accepting_identical_content_resign_writes_one_event(tmp_path):
    """PM ruling (row 3): accepting a re-signed protocol of identical content at
    Re-arm writes ONE append-only event; the frozen identity keeps the original id."""
    campaign, events = _resume_with(
        tmp_path, {**IDENTITY, "signature_id": "sig-2"}, {"sig-1": "sha256:d1", "sig-2": "sha256:d1"})
    cid = campaign.status()["campaign_id"]
    assert events == [{"signature_id": "sig-2", "campaign_id": cid, "frozen_signature_id": "sig-1"}]
    assert campaign._state["frozen_identity"]["signature_id"] == "sig-1"


def test_rearm_with_the_same_signature_writes_no_resign_event(tmp_path):
    _campaign, events = _resume_with(tmp_path, dict(IDENTITY), {"sig-1": "sha256:d1"})
    assert events == []


def test_resign_event_is_appended_once_and_leaves_drift_tracking_alone(tmp_path):
    from eeg.investigator_validation import InvestigatorValidationService

    store = InvestigatorValidationService(tmp_path / "validation", repository_root=tmp_path,
                                          commit_provider=lambda: "a" * 40)
    first = store.record_protocol_signature_rearm_resign(
        "sig-2", campaign_id="camp-1", frozen_signature_id="sig-1", timestamp="T1")
    again = store.record_protocol_signature_rearm_resign(
        "sig-2", campaign_id="camp-1", frozen_signature_id="sig-1", timestamp="T2")
    assert first["event"] == "resigned_identical_content"
    assert first["message"] == RESIGN_TEXT.format(cid="camp-1")
    assert again is None
    # a fresh store on the same root (a server restart) still writes it only once
    reread = InvestigatorValidationService(tmp_path / "validation", repository_root=tmp_path,
                                           commit_provider=lambda: "a" * 40)
    assert reread.record_protocol_signature_rearm_resign("sig-2", campaign_id="camp-1") is None
    # the drift transition rule for the same signature is unaffected
    assert reread.record_protocol_signature_currency("sig-2", drifted=False) is None
    assert reread.record_protocol_signature_currency("sig-2", drifted=True, reason="r")["event"] == "drift_seen"
    events = [e["event"] for e in reread.protocol_signature_drift_events()]
    assert events == ["resigned_identical_content", "drift_seen"]
    # append-only: the first line is unchanged
    assert reread.protocol_signature_drift_events()[0] == first


def test_live_orchestrator_wires_the_resign_recorder():
    import main

    orch = main.state.campaign_rearm.orchestrator()
    assert callable(orch._resign_recorder)


def test_rearm_refusal_on_a_live_drift_names_it_and_offers_re_arm_again(tmp_path):
    """[SOFTWARE] NIT-4 (PM ruling): when the live check fails during Re-arm the
    text says what drifted and that a temporary drift can be put back; it does not
    send the operator straight to End."""
    drift = "The EEG board identity changed since signing."

    async def scenario():
        campaign = await _paused(tmp_path, signed_content_digest={"sig-1": "sha256:d1"}.get)
        known = campaign.rearm_resume_refusal(
            {**IDENTITY, "signature_id": None, "signature_live_reason": drift})
        unknown = campaign.rearm_resume_refusal({**IDENTITY, "signature_id": None})
        return known, unknown

    known, unknown = asyncio.run(scenario())
    tail = ("If the drift is temporary (EEG Off, a different port), put it back and press "
            "Resume again; otherwise End this campaign.")
    assert drift in known and known.endswith(tail)
    assert "has changed since this campaign started" not in known
    assert unknown.endswith(tail)


def test_live_identity_carries_the_live_drift_reason(monkeypatch):
    import main

    st = main.state
    record = {"signature_id": "sig-1", "current": True, "snapshot": {"content": {}}}
    monkeypatch.setattr(st.investigator_validation, "latest_protocol_signature", lambda: record)
    monkeypatch.setattr(st.protocol_signing, "currency", lambda: {
        "status": "no_longer_current", "signature_id": "sig-1",
        "reason": "The EEG board identity changed since signing."})
    live = st.campaign_rearm.live_identity("hardware_system_test")
    assert live["signature_id"] is None
    assert live["signature_live_reason"] == "The EEG board identity changed since signing."


def test_signature_content_digest_by_id_from_history():
    from eeg.rearm_signature import signature_content_digest, signed_content_digest

    store = FakeSignatureStore([_record("sig-1", _content()), _record("sig-2", _content(), current=True)])
    assert signature_content_digest(store, "sig-1") == signed_content_digest(_content())
    assert signature_content_digest(store, "sig-1") == signature_content_digest(store, "sig-2")
    assert signature_content_digest(store, "sig-9") is None
    assert signature_content_digest(store, None) is None
    assert signature_content_digest(None, "sig-1") is None
    broken = FakeSignatureStore([{"signature_id": "sig-1", "snapshot": None}])
    assert signature_content_digest(broken, "sig-1") is None


# ---------------------------------------------------- routes: fixture (as test_d70)
@pytest.fixture()
def app_with_paused_campaign(tmp_path, monkeypatch):
    import main

    client = TestClient(main.app)
    hook = main.state.campaign_rearm
    orch = hook.orchestrator()
    saved = (orch._executor, orch._path, orch._state, orch._task)
    orch._executor = FakeExecutor()
    orch._path = tmp_path / "campaign_state.json"
    state = orch._idle_state()
    state.update(
        state="paused", purpose="hardware_system_test", run_count=4, completed_runs=2,
        run_ids=["run-01", "run-02"], pause_reason_code="run_start_refused",
        human_pause_reason="x", next_action="resume", frozen_identity=dict(IDENTITY),
    )
    state["campaign_id"] = "camp-deadends"
    orch._state = state
    orch._task = None
    orch._persist()
    saved_count = orch._confirmation_count
    orch._confirmation_count = lambda cid: hp.count_for_campaign(tmp_path, hp.LIVE_CAMPAIGN_CONTEXT, cid)
    budget = main.state.arm_attempt_budget
    budget.reset()
    yield client, main.state, orch
    budget.reset()
    orch._confirmation_count = saved_count
    orch._executor, orch._path, orch._state, orch._task = saved
    main.state.arm_manifest_store.clear_for_restart()


def _confirm(orch) -> None:
    record = hp.build_confirmation("Dr Example", orch.confirmation_target())
    hp.save_for_campaign(orch._path.parent, hp.LIVE_CAMPAIGN_CONTEXT, record)


def _exhaust(budget) -> None:
    budget.reset()
    for _ in range(budget.max_attempts):
        budget.consume()
    assert budget.exhausted


def _fake_attempt(monkeypatch, *, result):
    """Fake ``attempt_arm`` that keeps the real budget rule (refused when exhausted,
    one press consumed otherwise) and records the budget it saw."""
    import eeg.routes_arm as ra

    seen = []

    def attempt(st, bfm, payload=None, **_k):
        budget = st.arm_attempt_budget
        seen.append(budget.attempts_used)
        if budget.exhausted:
            return 409, {"error": "Readiness checks have failed on all 3 attempts. A reset is required before Arm may be pressed again."}
        budget.consume()
        status, body = result(st)
        return status, body

    monkeypatch.setattr(ra, "attempt_arm", attempt)
    return seen


def _armed(st):
    st.arm_manifest_store._manifest = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
    st.arm_attempt_budget.reset()
    return 200, {"state": "armed"}


def _failed_step(name, message, detail=None):
    def result(_st):
        return 200, {
            "state": "exhausted",
            "attempts": [{
                "attempt": 1, "passed": False,
                "steps": [
                    {"name": "connections", "passed": True, "message": "ok", "detail": {}},
                    {"name": name, "passed": False, "message": message, "detail": dict(detail or {})},
                ],
            }],
            "manifest": None,
        }
    return result


def _fake_continue(monkeypatch, state):
    resumed = []

    async def fake_continue(identity=None):
        resumed.append(identity)
        return {"resumed": True}

    monkeypatch.setattr(state.campaign_rearm, "continue_after_arm", fake_continue)
    return resumed


def test_route_rearm_with_identical_content_resign_is_offered(app_with_paused_campaign, monkeypatch):
    """The wiring: the live orchestrator resolves both ids in the stored history."""
    client, state, orch = app_with_paused_campaign
    store = FakeSignatureStore([_record("sig-1", _content()), _record("sig-2", _content(), current=True)])
    monkeypatch.setattr(state, "investigator_validation", store)
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: {**IDENTITY, "signature_id": "sig-2"})
    _confirm(orch)
    body = client.get("/api/campaign/status?purpose=hardware_system_test").json()
    assert body["rearm_resume_available"] is True, body["rearm_resume_refusal"]


def test_route_rearm_legacy_frozen_identity_resolves_signature_by_id(app_with_paused_campaign, monkeypatch):
    """A campaign frozen before this change carries only ``signature_id``; its content
    is found by id in the history (an older record, no longer current)."""
    client, state, orch = app_with_paused_campaign
    assert "signed_content_digest" not in orch.status()["frozen_identity"]
    older = _content(protocol_identity={
        "software": {"runtime_fingerprint": "fp-1", "commit": "old"},
        "methodology": {"version": "v1.0", "digest": "sha256:meth"},
    })
    store = FakeSignatureStore([_record("sig-1", older), _record("sig-2", _content(), current=True)])
    monkeypatch.setattr(state, "investigator_validation", store)
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: {**IDENTITY, "signature_id": "sig-2"})
    _confirm(orch)
    _fake_attempt(monkeypatch, result=_armed)
    resumed = _fake_continue(monkeypatch, state)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200, resp.text
    assert resumed and resp.json()["campaign_resume"] == {"resumed": True}


def test_route_rearm_changed_content_resign_is_refused(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    new_limits = _content(evidence={"quality_limits": {"record_id": "ql-2", "digest": "sha256:ql2"}})
    store = FakeSignatureStore([_record("sig-1", _content()), _record("sig-2", new_limits, current=True)])
    monkeypatch.setattr(state, "investigator_validation", store)
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: {**IDENTITY, "signature_id": "sig-2"})
    _confirm(orch)
    seen = _fake_attempt(monkeypatch, result=_armed)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "rearm_resume_refused"
    assert "signed protocol" in resp.json()["error"] and END in resp.json()["error"]
    assert seen == [] and orch.status()["state"] == "paused"


# ------------------------------------------------------------ row 9: the Arm budget
def test_rearm_of_paused_campaign_not_refused_by_exhausted_budget(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    _exhaust(state.arm_attempt_budget)
    seen = _fake_attempt(monkeypatch, result=_armed)
    resumed = _fake_continue(monkeypatch, state)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200, resp.text
    assert seen == [0], "the Re-arm refilled the 3-press budget before the full Arm"
    assert len(resumed) == 1


def test_each_failed_rearm_is_followed_by_a_refilled_budget(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    seen = _fake_attempt(monkeypatch, result=_failed_step("eeg_preflight", "Streaming has not started."))
    for _ in range(5):
        resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
        assert resp.status_code == 200 and resp.json()["state"] == "exhausted"
        assert orch.status()["state"] == "paused"
    assert seen == [0, 0, 0, 0, 0]


def test_plain_arm_still_refused_after_three_failed_presses(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: None)
    _exhaust(state.arm_attempt_budget)
    seen = _fake_attempt(monkeypatch, result=_armed)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert "failed on all 3 attempts" in resp.json()["error"]
    assert seen == [3] and state.arm_attempt_budget.exhausted


def test_plain_arm_budget_still_counts_presses(app_with_paused_campaign, monkeypatch):
    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: None)
    seen = _fake_attempt(monkeypatch, result=_failed_step("eeg_preflight", "Streaming has not started."))
    codes = [client.post("/api/arm", json={"purpose": "hardware_system_test"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 409]
    assert seen == [0, 1, 2, 3]


def test_rearm_refused_for_missing_placement_confirmation_keeps_budget(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _exhaust(state.arm_attempt_budget)  # and no placement confirmation recorded
    seen = _fake_attempt(monkeypatch, result=_armed)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "rearm_resume_refused"
    assert "Confirm the headset placement" in resp.json()["error"]
    assert seen == [] and state.arm_attempt_budget.exhausted


def test_main_code_change_block_still_refuses_and_keeps_budget(app_with_paused_campaign, monkeypatch):
    import eeg.routes_campaign as rc

    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: "main")
    monkeypatch.setattr(rc.boundary_contact, "active_block", lambda _base: None)
    blocked = "The software has changed since this Main collection started; a code change blocks a Main resume."
    monkeypatch.setattr(rc, "main_runtime_refusal", lambda _state, _controller: blocked)
    _exhaust(state.arm_attempt_budget)
    seen = _fake_attempt(monkeypatch, result=_armed)
    resp = client.post("/api/arm", json={"purpose": "main"})
    assert resp.status_code == 409 and resp.json()["error"] == blocked
    assert seen == [] and state.arm_attempt_budget.exhausted


def test_rearm_refill_leaves_precheck_and_retry_counters_alone(app_with_paused_campaign, monkeypatch):
    from eeg import campaign_auto_retry as car
    from eeg.pair_state_machine import PRE_CHECK_MAX_ATTEMPTS

    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    machine = state.protocols.pair_state_machine
    monkeypatch.setattr(machine, "precheck_attempts", 2)
    orch._state.update(auto_retry_streak=4, auto_retry_streak_floor_run=3)
    _exhaust(state.arm_attempt_budget)
    _fake_attempt(monkeypatch, result=_failed_step("eeg_preflight", "Streaming has not started."))
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200
    assert machine.precheck_attempts == 2 and PRE_CHECK_MAX_ATTEMPTS == 3
    assert orch._state["auto_retry_streak"] == 4 and orch._state["auto_retry_streak_floor_run"] == 3
    # A contact check that names channels is still never retried automatically.
    assert car.classify_retry_cause("preflight_impedance_failed", "Pre-flight impedance failed: CH03 contact 812 kOhm") is None


def test_rearm_with_boundary_block_is_refused_and_keeps_budget(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    # D-158 (Option 1): a contact block no longer refuses Resume; a not-valid block still does.
    orch._executor.block = {"channels": ["CH03"], "kind": "post_scan_not_valid"}
    _exhaust(state.arm_attempt_budget)
    seen = _fake_attempt(monkeypatch, result=_armed)
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409 and "boundary-contact block" in resp.json()["error"]
    assert seen == [] and state.arm_attempt_budget.exhausted


# ----------------------------------------------------- audit rows 10, 12: text only
SETTLING = (
    "A signed refresh-settling approval from the headset response check is required and was not "
    "found. Run the headset response check on Preparation (step 4), then review and sign the protocol."
)
POLICY = "Approved operational QC thresholds are absent"


def test_rearm_paused_409_refusal_text_is_passed_through_unchanged(app_with_paused_campaign, monkeypatch):
    """Audit row 5 "B": the row-5 rewrite of a pre-sequence 409 is removed (Arm no
    longer refuses for the headset response check). A paused Re-arm's 409 keeps its text."""
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    refusal = "headset not prepared: guardian_pause. Press Connect both devices (Preparation step 2)."
    _fake_attempt(monkeypatch, result=lambda _st: (409, {"error": refusal, "reason_code": "headset_not_prepared"}))
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 409
    assert resp.json()["error"] == refusal
    assert resp.json()["reason_code"] == "headset_not_prepared"
    assert orch.status()["state"] == "paused"


def test_rearm_paused_policy_refusal_names_end_campaign(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    _fake_attempt(monkeypatch, result=_failed_step("policy_approvals", POLICY))
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200
    step = resp.json()["attempts"][-1]["steps"][-1]
    assert step["message"].startswith(POLICY)
    assert "quality-limits press is refused" in step["message"] and END in step["message"]


def test_rearm_paused_settling_refusal_names_resign_not_headset_check(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "live_identity", lambda purpose=None: dict(IDENTITY))
    _confirm(orch)
    _fake_attempt(monkeypatch, result=_failed_step(
        "refresh_settling", SETTLING, {"reason": "fixed_settling_approval_not_signed"}))
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.status_code == 200
    message = resp.json()["attempts"][-1]["steps"][-1]["message"]
    assert "Run the headset response check on Preparation (step 4)" not in message
    assert "Sign the protocol again" in message
    # D-70 kept (human researcher via PM 6903093879, 2026-11-15): the check is refused
    # while paused; resume on the same hardware, or End when the hardware changed.
    assert "allowed while paused" not in message
    assert message.endswith(
        "Resume with the same EEG board and headset; no new headset check is needed. "
        "If the hardware changed, End this campaign and start a new one.")


def test_plain_arm_refusal_texts_are_unchanged(app_with_paused_campaign, monkeypatch):
    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: None)
    _fake_attempt(monkeypatch, result=_failed_step(
        "refresh_settling", SETTLING, {"reason": "fixed_settling_approval_not_signed"}))
    resp = client.post("/api/arm", json={"purpose": "hardware_system_test"})
    assert resp.json()["attempts"][-1]["steps"][-1]["message"] == SETTLING


def test_main_rearm_texts_are_not_rewritten(app_with_paused_campaign, monkeypatch):
    """Main has no End campaign; its refusals are never told to End."""
    import eeg.routes_campaign as rc

    client, state, _orch = app_with_paused_campaign
    monkeypatch.setattr(state.campaign_rearm, "paused_purpose", lambda: "main")
    monkeypatch.setattr(rc.boundary_contact, "active_block", lambda _base: None)
    monkeypatch.setattr(rc, "main_runtime_refusal", lambda _state, _controller: None)
    _fake_attempt(monkeypatch, result=_failed_step(
        "refresh_settling", SETTLING, {"reason": "fixed_settling_approval_not_signed"}))
    resp = client.post("/api/arm", json={"purpose": "main"})
    assert resp.json()["attempts"][-1]["steps"][-1]["message"] == SETTLING


@pytest.mark.real_immersive_requirement
def test_attempt_arm_does_not_refuse_for_a_missing_headset_check_record(tmp_path, monkeypatch):
    """Audit row 5 "B": with no headset response check on record, ``attempt_arm``
    (the one path Arm and Re-arm share) is no longer refused for it and carries no
    ``immersive_check_required`` reason code; it goes on to the next check (here the
    study configuration, stubbed invalid so the bare doubles stop cleanly)."""
    import eeg.routes_arm as routes_arm
    import vr.refresh_response_check as rrc
    from eeg import study_config
    from eeg.api_models import ArmSequencePayload

    monkeypatch.setattr(rrc, "DEFAULT_RECORD_ROOT", tmp_path)
    monkeypatch.setattr(routes_arm, "build_readiness_checks", lambda state, bfm: {})

    def _invalid():
        raise study_config.StudyConfigError("stub: stop here")

    monkeypatch.setattr(routes_arm.study_config, "fingerprint", _invalid)
    consumed = []
    source = type("S", (), {"value": "emulator"})
    vr_state = type("V", (), {"hardware_identifier": "quest-A", "active_source": source(), "emulated": True})()
    eeg_state = type("E", (), {"hardware_identifier": "BOARD-A", "active_source": source()})()
    st = SimpleNamespace(
        quest=SimpleNamespace(is_emulator_enabled=True),
        vr_device=SimpleNamespace(state=vr_state),
        eeg_device=SimpleNamespace(state=eeg_state),
        arm_attempt_budget=SimpleNamespace(exhausted=False, consume=lambda: consumed.append(1)),
        arm_manifest_store=SimpleNamespace(current=lambda: None),
    )
    assert rrc.immersive_requirement_refusal_text("quest-A", "emulator") is not None  # nothing on record
    status, body = routes_arm.attempt_arm(st, object(), ArmSequencePayload(purpose="hardware_system_test"))
    assert status == 409 and body["error"].startswith("Study configuration is invalid"), body
    assert "reason_code" not in body
    assert consumed == [1]


# ------------------------------------------------------- Restart while a campaign runs
def test_arm_restart_refused_while_campaign_running(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    orch._state["state"] = "running"
    monkeypatch.setattr(orch, "_task", SimpleNamespace(done=lambda: False))
    manifest = SimpleNamespace(configuration={"purpose": "hardware_system_test"})
    state.arm_manifest_store._manifest = manifest
    _exhaust(state.arm_attempt_budget)
    resp = client.post("/api/arm/restart", json={"ack_warning": True})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "arm_restart_refused_campaign_running"
    assert "Pause after this pair" in resp.json()["error"]
    assert state.arm_manifest_store.current() is manifest
    assert state.arm_attempt_budget.exhausted


def test_arm_restart_refused_while_main_collection_running(app_with_paused_campaign, monkeypatch):
    client, state, orch = app_with_paused_campaign
    orch._state["state"] = "ended"
    controller = state.main_collection_controller
    monkeypatch.setattr(controller, "status", lambda **_k: {"state": "acquiring"})
    manifest = SimpleNamespace(configuration={"purpose": "main"})
    state.arm_manifest_store._manifest = manifest
    resp = client.post("/api/arm/restart", json={"ack_warning": True})
    assert resp.status_code == 409
    assert resp.json()["reason_code"] == "arm_restart_refused_campaign_running"
    assert state.arm_manifest_store.current() is manifest


def test_arm_restart_rechecks_running_after_withdrawing_the_main_retry(app_with_paused_campaign, monkeypatch):
    """[SOFTWARE] MINOR-3: a campaign that becomes running while Restart awaits the
    Main automatic-retry withdrawal must still refuse, before the frozen Arm record
    is cleared."""
    import eeg.routes_arm as ra

    client, state, orch = app_with_paused_campaign
    orch._state["state"] = "ended"
    controller = state.main_collection_controller
    main_state = {"state": "idle"}
    monkeypatch.setattr(controller, "status", lambda **_k: dict(main_state))
    manifest = SimpleNamespace(configuration={"purpose": "main"})
    state.arm_manifest_store._manifest = manifest

    async def withdraw(_state, _reason):
        main_state["state"] = "acquiring"  # the Main retry started a collection meanwhile
        return True

    monkeypatch.setattr(ra, "withdraw_main_auto_retry", withdraw)
    resp = client.post("/api/arm/restart", json={"ack_warning": True})
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "arm_restart_refused_campaign_running"
    assert state.arm_manifest_store.current() is manifest


def test_arm_restart_running_guard_is_off_when_nothing_runs(app_with_paused_campaign, monkeypatch):
    _client, state, orch = app_with_paused_campaign
    orch._state["state"] = "ended"
    controller = state.main_collection_controller
    monkeypatch.setattr(controller, "status", lambda **_k: {"state": "idle"})
    assert state.campaign_rearm.running_refusal() is None
    orch._state["state"] = "paused"
    assert state.campaign_rearm.running_refusal() is None
