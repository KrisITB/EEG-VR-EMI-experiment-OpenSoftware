"""P5 (pre-freeze batch, inventory cluster 4): the legacy technical-validation
workflows (dry hardware, phantom reversal pair), their QC builder and sealed
QC publication, and the unsigned technical-validation-set writer are deleted.
The live Cyton-Daisy timing workflow the Protocol signature reads stays. The
fail-closed reader for an unsigned set still on disk (finding L1) is tested in
tests/test_l1_unsigned_technical_validation_set_fails_closed.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.investigator_validation import InvestigatorValidationService


def test_legacy_unsigned_writer_and_component_list_are_gone(tmp_path):
    import eeg.investigator_validation as module

    assert not hasattr(InvestigatorValidationService, "approve_technical_validation_set")
    assert not hasattr(InvestigatorValidationService, "technical_validation_components")
    assert not hasattr(module, "REQUIRED_TECHNICAL_VALIDATION_COMPONENTS")
    snapshot = InvestigatorValidationService(tmp_path / "decisions").snapshot()
    assert "required_technical_validation_components" not in snapshot


def test_dry_and_phantom_reversal_profiles_are_gone(tmp_path):
    from eeg.testing.contracts import WORKFLOW_PROFILES
    from eeg.testing.operator_catalog import DIAGNOSTIC_COMPONENT_TOTALS, DIAGNOSTIC_WORKFLOW_ORDER
    from eeg.testing.technical_workflows import (
        PROFILES,
        TechnicalValidationWorkflowService,
        TechnicalWorkflowError,
    )

    for profile in ("technical_validation_dry.v1", "technical_validation_phantom_reversal.v1"):
        assert profile not in PROFILES
        assert profile not in WORKFLOW_PROFILES
        assert profile not in DIAGNOSTIC_WORKFLOW_ORDER
        assert profile not in DIAGNOSTIC_COMPONENT_TOTALS
    # The live timing profile the Protocol signature reads stays.
    assert "technical_validation_cyton_daisy_timing.v1" in PROFILES
    service = TechnicalValidationWorkflowService(
        tmp_path / "workflows", data_root=tmp_path / "data"
    )
    for name in ("complete_run_qc", "confirm_next_run", "record_phantom_impedance_pair",
                 "record_completed_phantom_impedance"):
        assert not hasattr(service, name)
    with pytest.raises(TechnicalWorkflowError, match="unknown guided technical-validation workflow"):
        service.begin(
            "technical_validation_phantom_reversal.v1",
            equipment={"real_eeg": True, "daisy": True, "sd": True, "clock": "1x"},
            operator_confirmed=True, input_confirmed=True,
        )


def test_technical_qc_builder_and_sealed_qc_publication_modules_are_gone():
    import importlib.util

    assert importlib.util.find_spec("eeg.testing.technical_qc") is None
    assert importlib.util.find_spec("eeg.technical_validation.qc_publication") is None


@pytest.mark.parametrize(
    "method, path",
    [
        ("post", "/api/diagnostics/testing/technical-workflows/technical-abc/continue"),
        ("post", "/api/diagnostics/testing/technical-workflows/technical-abc/phantom-impedance"),
    ],
)
def test_reversal_and_manual_phantom_import_routes_are_absent(method, path):
    app = FastAPI()
    from eeg.routes_testing import register_testing_routes

    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=SimpleNamespace(),
        investigator_validation=SimpleNamespace(),
    ))
    paths = {route.path for route in app.routes}
    assert "/api/diagnostics/testing/technical-workflows/{workflow_id}/continue" not in paths
    assert "/api/diagnostics/testing/technical-workflows/{workflow_id}/phantom-impedance" not in paths
    response = getattr(TestClient(app), method)(path, json={})
    assert response.status_code in {404, 405}



def _saved_retired_state(service, profile="technical_validation_dry.v1", **fields) -> dict:
    """A saved state of a deleted workflow, as it can still be on disk."""

    state = {
        "schema_version": "technical_validation_guided_workflow_state.v1",
        "workflow_id": "technical-retired0001",
        "workflow_profile": profile,
        "purpose": "TECHNICAL_VALIDATION",
        "status": "complete",
        "created_at": "2026-09-20T10:00:00+00:00",
        "updated_at": "2026-09-20T10:00:00+00:00",
        "result": {
            "status": "passed", "evaluable": True, "passed": True,
            "selection_eligible": True, "formal_slot_effect": "none",
        },
        "publication": {"result_id": "legacy-publication"},
        **fields,
    }
    service.save(state["workflow_id"], state)
    return state


def test_start_route_refuses_a_retired_profile_before_any_hardware_probe(tmp_path):
    """P5 fix round (software N4): the profile is checked before the
    hardware/ADB probe, so a retired or unknown profile never probes."""

    from eeg.routes_testing import register_testing_routes
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    probes = []

    class _Probe:
        def adb_status(self):
            probes.append("adb")
            return {"authorized": True}

    class _Device:
        def __init__(self, name):
            self.name = name

        @property
        def state(self):
            probes.append(self.name)
            raise AssertionError("hardware probe must not run for a retired profile")

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=workflows,
        investigator_validation=SimpleNamespace(),
        testing_campaigns=SimpleNamespace(active_workflow=lambda: None),
        cyton_aux_probe=SimpleNamespace(status=lambda: {"status": "idle"}),
        eeg_device=_Device("eeg"), vr_device=_Device("vr"), quest=_Probe(),
    ))
    for profile in ("technical_validation_dry.v1", "technical_validation_phantom_reversal.v1"):
        response = TestClient(app).post(
            f"/api/diagnostics/testing/technical-workflows/{profile}",
            json={"operator_confirmed": True, "input_confirmed": True},
        )
        assert response.status_code == 409
        assert "unknown guided technical-validation workflow" in response.json()["error"]
    assert probes == []
    assert workflows.list() == []


@pytest.mark.parametrize("status", ["running", "queued", "complete"])
def test_stop_route_refuses_a_saved_retired_workflow_and_leaves_it_unchanged(tmp_path, status):
    """P5 fix round (software M4): the generic stop branch served only the
    deleted profiles; it would rewrite a saved record to "incomplete" and stop
    the protocol conductor. Now any profile other than the two live ones has
    no stop (409), like the SD-recheck route."""

    from eeg.routes_testing import register_testing_routes
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    stops = []

    async def _stop(reason):
        stops.append(reason)

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    saved = _saved_retired_state(workflows, status=status)
    before = workflows.status(saved["workflow_id"])
    app = FastAPI()
    register_testing_routes(app, SimpleNamespace(
        technical_validation_workflows=workflows,
        investigator_validation=SimpleNamespace(),
        protocol_conductor=SimpleNamespace(stop=_stop),
    ))
    response = TestClient(app).post(
        f"/api/diagnostics/testing/technical-workflows/{saved['workflow_id']}/stop"
    )
    assert response.status_code == 409
    assert response.json()["error"] == "this saved workflow has no stop"
    assert stops == []
    assert workflows.status(saved["workflow_id"]) == before


def test_a_saved_passing_retired_result_is_never_eligible(tmp_path):
    """P5 fix round (software M5): a complete, passed result of a deleted
    profile is history only: result_authority says not eligible with the
    retired reason, and no decision on it is possible."""

    from eeg.testing.operator_catalog import saved_diagnostic_results
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    saved = _saved_retired_state(workflows)
    authority = workflows.result_authority(saved["workflow_id"])
    assert authority["eligible"] is False
    assert authority["reason"] == "saved result belongs to a retired technical-validation workflow"

    decisions = InvestigatorValidationService(tmp_path / "decisions")
    assert decisions.selected_evidence() == {}
    # Still listed as saved history.
    rows = saved_diagnostic_results([], {}, technical_workflows=workflows.list())
    assert [row["result_id"] for row in rows] == [saved["workflow_id"]]


@pytest.mark.parametrize(
    "profile, title",
    [
        ("technical_validation_dry.v1", "Check the complete recording system (removed check)"),
        ("technical_validation_phantom_reversal.v1", "Check the final physical setup with the phantom (removed check)"),
        ("no_such_profile.v1", "Removed check"),
    ],
)
def test_saved_result_of_a_removed_check_reads_as_history(tmp_path, profile, title):
    """P5 fix round (ui-ux U3): a saved result of a removed check shows a plain
    title and no 'restart the check' next step."""

    from eeg.testing.operator_catalog import saved_diagnostic_results
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    _saved_retired_state(workflows, profile=profile, status="awaiting_operator")
    (row,) = saved_diagnostic_results([], {}, technical_workflows=workflows.list())
    assert row["test_name"] == title
    assert "restart" not in row["next_action"]
    assert "removed" in row["next_action"]
    assert "removed" in row["result_summary"]
    assert row["technical_details"]["workflow_profile"] == profile


def test_saved_result_of_a_removed_check_gets_no_applicability_controls(tmp_path):
    """P5 fix round 2 (ui-ux R1): the catalog attaches result applicability
    (the Use / Supersede / Mark revalidation controls) only to saved results
    of a live profile, never to a removed check's saved result."""

    from eeg.routes_testing import attach_result_applicability
    from eeg.testing.operator_catalog import saved_diagnostic_results
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    _saved_retired_state(workflows)
    live = _saved_retired_state(
        workflows, profile="technical_validation_cyton_daisy_timing.v1",
        workflow_id="technical-live000001",
        result={"status": "candidate_review_required"},
    )
    rows = saved_diagnostic_results([], {}, technical_workflows=workflows.list())
    decisions = InvestigatorValidationService(tmp_path / "decisions")
    attach_result_applicability(rows, decisions)
    by_id = {row["result_id"]: row for row in rows}
    assert "applicability" not in by_id["technical-retired0001"]
    assert "current_evidence" not in by_id["technical-retired0001"]
    assert "applicability" in by_id[live["workflow_id"]]


def test_unreadable_saved_record_is_not_called_a_removed_check():
    """P5 fix round 2 (eeg F2)."""

    from eeg.testing.operator_catalog import saved_diagnostic_results

    (row,) = saved_diagnostic_results(
        [], {}, technical_workflows=[{"workflow_id": "technical-broken01", "status": "unreadable"}]
    )
    assert row["test_name"] == "Unreadable saved record"
    assert "removed" not in row["test_name"]
    assert "could not be read" in row["result_summary"]
    assert "restart" not in row["next_action"]


@pytest.mark.parametrize(
    "profile, title, equipment",
    [
        ("technical_validation_dry.v1", "Check the complete recording system (removed check)", "Cyton + Quest"),
        ("technical_validation_phantom_reversal.v1",
         "Check the final physical setup with the phantom (removed check)", "Cyton + Quest"),
        ("no_such_profile.v1", "Removed check", "Not recorded"),
    ],
)
def test_removed_check_titles_and_equipment(tmp_path, profile, title, equipment):
    """P5 fix round 2 (eeg F3, ui-ux R4): both deleted profiles required a real
    Quest; an unknown removed profile gets a plain title and 'Not recorded'."""

    from eeg.testing.operator_catalog import saved_diagnostic_results
    from eeg.testing.technical_workflows import TechnicalValidationWorkflowService

    workflows = TechnicalValidationWorkflowService(tmp_path / "workflows", data_root=tmp_path / "data")
    _saved_retired_state(workflows, profile=profile)
    (row,) = saved_diagnostic_results([], {}, technical_workflows=workflows.list())
    assert row["test_name"] == title
    assert row["equipment_type"] == equipment
