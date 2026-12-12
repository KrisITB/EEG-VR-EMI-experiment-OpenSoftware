"""P6 (pre-freeze batch, inventory cluster 5): retired Workflow 5, the empirical
refresh-settling collector, is deleted: its collector, workflow profile,
service methods, routes and empirical method body. A saved record of it that is
still on disk is history only. The method/policy/result-schema constants stay
(live code stamps them), and so does the report-download reader. The Main
settling reader's fail-closed change is tested in
tests/test_p6_main_settling_reader_fails_closed.py.
"""

from __future__ import annotations

import importlib.util
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.investigator_validation import InvestigatorValidationService
from eeg.routes_testing import register_testing_routes
from eeg.testing.technical_workflows import TechnicalValidationWorkflowService, TechnicalWorkflowError

SETTLING_PROFILE = "technical_validation_refresh_settling.v1"


def _workflows(tmp_path) -> TechnicalValidationWorkflowService:
    return TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")


def _saved_settling_state(service, **fields) -> dict:
    """A complete Workflow 5 record as it can still be on disk."""

    state = {
        "schema_version": "technical_validation_guided_workflow_state.v1",
        "workflow_id": "technical-settling0001",
        "workflow_profile": SETTLING_PROFILE,
        "purpose": "TECHNICAL_VALIDATION",
        "status": "complete",
        "created_at": "2026-09-20T10:00:00+00:00",
        "updated_at": "2026-09-20T10:00:00+00:00",
        "result": {
            "status": "candidate_review_required", "scientific_authority": False,
            "main_slot_effect": "none",
            "global_recommendation": {"recommended_stabilization_s": 2.5},
        },
        "publication": {"result_id": "legacy-settling-publication"},
        "server_evidence": {"evidence_id": "e", "digest": "d", "relative_path": "x.json"},
        **fields,
    }
    service.save(state["workflow_id"], state)
    return state


def test_collector_module_and_empirical_method_body_are_gone():
    assert importlib.util.find_spec("eeg.testing.refresh_settling_collector") is None
    import eeg.technical_validation.refresh_settling as method

    for name in (
        "RefreshSettlingAssessmentPolicy", "assess_refresh_settling",
        "deterministic_transition_schedule", "publish_refresh_settling_result",
        "render_refresh_settling_report", "SD_FREQUENCIES_HZ", "WIRELESS_FREQUENCIES_HZ",
        "REFRESH_RATES_HZ", "REPORT_NAME",
    ):
        assert not hasattr(method, name), name
    assert sorted(method.__all__) == ["METHOD_ID", "POLICY_ID", "RESULT_SCHEMA"]


def test_helpers_orphaned_by_the_collector_are_gone():
    import eeg.phase
    import vr.refresh_adherence

    assert not hasattr(eeg.phase, "exact_hann_power_signature")
    assert not hasattr(vr.refresh_adherence, "retained_adherence_succeeded")


def test_settling_method_constants_are_kept_unchanged():
    """Live code (main_experiment, protocol_start_service, run_manager,
    scheduler, conductor) stamps these strings on every Run and Main attempt."""

    from eeg.technical_validation.refresh_settling import METHOD_ID, POLICY_ID, RESULT_SCHEMA

    assert METHOD_ID == "technical_validation_refresh_settling_method.v3"
    assert POLICY_ID == METHOD_ID
    assert RESULT_SCHEMA == "technical_validation_refresh_settling_result.v3"


def test_settling_profile_and_service_methods_are_gone(tmp_path):
    from eeg.testing.contracts import WORKFLOW_PROFILES
    from eeg.testing.operator_catalog import DIAGNOSTIC_COMPONENT_TOTALS, DIAGNOSTIC_WORKFLOW_ORDER
    from eeg.testing.technical_workflows import PROFILES

    assert SETTLING_PROFILE not in PROFILES
    assert SETTLING_PROFILE not in WORKFLOW_PROFILES
    assert SETTLING_PROFILE not in DIAGNOSTIC_WORKFLOW_ORDER
    assert SETTLING_PROFILE not in DIAGNOSTIC_COMPONENT_TOTALS
    assert WORKFLOW_PROFILES["technical_validation_cyton_daisy_timing.v1"]["next_workflow"] is None
    service = _workflows(tmp_path)
    for name in (
        "prepare_refresh_settling_workflow", "get_refresh_settling_status",
        "start_refresh_settling_workflow", "reconcile", "complete_refresh_assessment",
        "finalize_refresh_settling_result", "save_server_refresh_evidence",
        "save_server_refresh_draft", "load_server_refresh_draft",
        "resume_server_refresh_assessment", "complete_server_refresh_assessment",
        "mark_protocol_started",
    ):
        assert not hasattr(service, name), name
    with pytest.raises(TechnicalWorkflowError, match="unknown guided technical-validation workflow"):
        service.begin(
            SETTLING_PROFILE,
            equipment={"real_eeg": True, "daisy": True, "sd": True, "clock": "1x"},
            operator_confirmed=True, input_confirmed=True,
        )


def test_assessment_route_is_absent():
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=SimpleNamespace(),
        investigator_validation=SimpleNamespace(),
    ))
    paths = {route.path for route in app.routes}
    assert "/api/diagnostics/testing/technical-workflows/{workflow_id}/assessment" not in paths
    response = TestClient(app).post(
        "/api/diagnostics/testing/technical-workflows/technical-abc/assessment",
        json={"evidence_id": "e"},
    )
    assert response.status_code in {404, 405}


def test_start_route_refuses_the_settling_profile_before_any_hardware_probe(tmp_path):
    probes = []

    class _Device:
        def __init__(self, name):
            self.name = name

        @property
        def state(self):
            probes.append(self.name)
            raise AssertionError("hardware probe must not run for a retired profile")

    workflows = _workflows(tmp_path)
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=workflows,
        investigator_validation=SimpleNamespace(),
        testing_campaigns=SimpleNamespace(active_workflow=lambda: None),
        cyton_aux_probe=SimpleNamespace(status=lambda: {"status": "idle"}),
        eeg_device=_Device("eeg"), vr_device=_Device("vr"),
        quest=SimpleNamespace(adb_status=lambda: probes.append("adb") or {"authorized": True}),
    ))
    response = TestClient(app).post(
        f"/api/diagnostics/testing/technical-workflows/{SETTLING_PROFILE}",
        json={"operator_confirmed": True, "input_confirmed": True, "daisy_attached": True,
              "sd_ready": True},
    )
    assert response.status_code == 409
    assert "unknown guided technical-validation workflow" in response.json()["error"]
    assert probes == []
    assert workflows.list() == []


@pytest.mark.parametrize("status", ["running", "awaiting_sd", "complete"])
def test_saved_settling_record_has_no_stop_no_sd_recheck_and_no_status_reconcile(tmp_path, status):
    stops = []

    async def _stop(reason):
        stops.append(reason)

    workflows = _workflows(tmp_path)
    saved = _saved_settling_state(workflows, status=status)
    before = workflows.status(saved["workflow_id"])
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=workflows,
        investigator_validation=SimpleNamespace(),
        protocol_conductor=SimpleNamespace(
            stop=_stop,
            status=lambda: (_ for _ in ()).throw(AssertionError("no reconcile for a retired record")),
        ),
    ))
    client = TestClient(app)
    base = f"/api/diagnostics/testing/technical-workflows/{saved['workflow_id']}"
    stopped = client.post(f"{base}/stop")
    assert stopped.status_code == 409
    assert stopped.json()["error"] == "this saved workflow has no stop"
    recheck = client.post(f"{base}/sd/recheck")
    assert recheck.status_code == 409
    assert recheck.json()["error"] == "this saved workflow has no matched-SD continuation"
    status_response = client.get(base)
    assert status_response.status_code == 200
    assert status_response.json() == before
    assert stops == []
    assert workflows.status(saved["workflow_id"]) == before


def test_saved_settling_result_is_never_eligible_and_takes_no_decision(tmp_path):
    from eeg.testing.operator_catalog import saved_diagnostic_results

    workflows = _workflows(tmp_path)
    saved = _saved_settling_state(workflows)
    authority = workflows.result_authority(saved["workflow_id"])
    assert authority["eligible"] is False
    assert authority["reason"] == "saved result belongs to a retired technical-validation workflow"

    decisions = InvestigatorValidationService(tmp_path / "decisions")
    assert decisions.selected_evidence() == {}
    assert decisions.load()["result_applicability"] == []

    rows = saved_diagnostic_results([], {}, technical_workflows=workflows.list())
    assert [row["result_id"] for row in rows] == [saved["workflow_id"]]
    assert rows[0]["test_name"] == "Measure refresh-change settling time (removed check)"
    assert rows[0]["equipment_type"] == "Cyton + Quest"
    # F6: the equipment filter agrees with the displayed equipment.
    assert rows[0]["filters"][0] == "cyton_quest"
    assert "cannot be selected as current evidence" in rows[0]["next_action"]


def test_report_download_reader_still_serves_a_saved_settling_report(tmp_path):
    """MUST STAY: the raw-report reader still finds refresh_settling_report.md
    inside a saved record's own publications folder."""

    workflows = _workflows(tmp_path)
    publication = workflows._path("technical-settling0001") / "publications" / "result-1"
    publication.mkdir(parents=True)
    (publication / "refresh_settling_report.md").write_text("# saved settling report\n", encoding="utf-8")
    _saved_settling_state(workflows, publication={"path": str(publication)})
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=workflows,
        investigator_validation=SimpleNamespace(),
    ))
    response = TestClient(app).get(
        "/api/diagnostics/testing/technical-workflows/technical-settling0001/report/raw"
    )
    assert response.status_code == 200
    assert response.text == "# saved settling report\n"


def test_start_payload_no_longer_accepts_a_webxr_declaration(tmp_path):
    """P6 fix F3: the WebXR declaration was checked only by the deleted
    settling profile. It is no longer part of the start payload (extra fields
    are refused), so it cannot be recorded as if it had been verified."""

    from eeg.routes_testing import TechnicalWorkflowStartPayload

    assert "webxr_confirmed" not in TechnicalWorkflowStartPayload.model_fields
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=_workflows(tmp_path),
        investigator_validation=SimpleNamespace(),
    ))
    response = TestClient(app).post(
        "/api/diagnostics/testing/technical-workflows/technical_validation_cyton_daisy_timing.v1",
        json={"operator_confirmed": True, "webxr_confirmed": True},
    )
    assert response.status_code == 422
