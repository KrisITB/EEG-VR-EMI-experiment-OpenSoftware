from __future__ import annotations

import inspect
import json
import os
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import pytest

os.environ.setdefault("NUMBA_DISABLE_JIT", "1")
os.environ.setdefault("MNE_DONTWRITE_HOME", "true")

from eeg.api_models import ProtocolStartPayload
from eeg.protocol_start_service import start_protocol_use_case
from eeg.routes_protocols import register_protocol_routes
from eeg.routes_testing import register_testing_routes
import eeg.protocol_start_service as protocol_start_service
import eeg.routes_protocols as routes_protocols
import eeg.routes_testing as routes_testing


class _Mode:
    def __init__(self, value: str):
        self.value = value


class _DeviceState:
    def __init__(self, *, active: str, selected: str):
        self.active_source = _Mode(active)
        self.selected_mode = _Mode(selected)
        self.hardware_identifier = None

    def to_dict(self) -> dict:
        return {
            "active_source": self.active_source.value,
            "selected_mode": self.selected_mode.value,
            "hardware_identifier": self.hardware_identifier,
        }


class _Protocols:
    active_run = None

    def __init__(self):
        self.started_config = None

    def get_protocol(self, hypothesis_name: str):
        assert hypothesis_name == "demo_protocol"
        return SimpleNamespace(headset="Quest 2", to_dict=lambda: {"id": hypothesis_name})

    def start(self, hypothesis_name: str, *, board_manager, config: dict) -> dict:
        assert hypothesis_name == "demo_protocol"
        self.started_config = config
        return {"run_id": "demo-run-1", "config": config}

    def status(self) -> dict:
        return {"active_run": {"run_id": "demo-run-1"}}


class _WebSockets:
    def __init__(self):
        self.messages = []

    async def broadcast(self, message: str) -> None:
        self.messages.append(json.loads(message))


def _service_dependencies():
    protocols = _Protocols()
    state = SimpleNamespace(
        acquisition_purpose=SimpleNamespace(status=lambda: {"purpose": None}),
        protocols=protocols,
        vr_device=SimpleNamespace(state=_DeviceState(active="emulator", selected="emulator")),
        eeg_device=SimpleNamespace(state=_DeviceState(active="hardware", selected="hardware")),
        quest=SimpleNamespace(is_emulator_enabled=False),
        protocol_runtime=SimpleNamespace(),
        protocol_conductor=SimpleNamespace(status=lambda: {"phase": "idle"}),
        operator_gate=SimpleNamespace(status=lambda: {"status": "idle"}),
        # AUD15-08(c): no Arm session frozen for this fixture's state, so
        # start_protocol_use_case falls back to eeg.study_config.fingerprint()
        # against the real on-disk config/study_config.yaml.
        arm_manifest_store=SimpleNamespace(current=lambda: None),
    )
    bfm = SimpleNamespace(
        is_emulator=False,
        is_streaming=True,
        board=object(),
        recovery_required=False,
        _impedance_running=False,
    )
    return state, bfm, _WebSockets()


@pytest.mark.asyncio
async def test_service_starts_without_fastapi_or_route_lookup(monkeypatch) -> None:
    state, bfm, ws_mgr = _service_dependencies()
    monkeypatch.setattr(protocol_start_service, "_build_execution_plan", lambda *args, **kwargs: {})

    result = await start_protocol_use_case(
        state=state,
        bfm=bfm,
        ws_mgr=ws_mgr,
        hypothesis_name="demo_protocol",
        payload=ProtocolStartPayload(operator_gated=False, auto_execute=False),
    )

    assert result["status"] == "started"
    assert result["run_id"] == "demo-run-1"
    assert state.protocols.started_config["operator_gated"] is False
    assert ws_mgr.messages == [
        {"type": "protocol_status", "protocol": {"active_run": {"run_id": "demo-run-1"}}}
    ]


def _protocol_app(monkeypatch, service_result, tmp_path):
    calls = []

    async def fake_start_protocol_use_case(**kwargs):
        calls.append(kwargs)
        return service_result

    monkeypatch.setattr(routes_protocols, "start_protocol_use_case", fake_start_protocol_use_case)
    app = FastAPI()
    state = SimpleNamespace(
        attempt_registry=SimpleNamespace(data_root=tmp_path),
        operational_notifications=None,
    )
    bfm = SimpleNamespace()
    ws_mgr = SimpleNamespace()
    register_protocol_routes(app, state, bfm, ws_mgr)
    return app, calls, state, bfm, ws_mgr


def _registered_endpoint(app: FastAPI, path: str, method: str):
    for route in app.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError(f"route not registered: {method} {path}")


@pytest.mark.asyncio
async def test_protocol_route_delegates_and_preserves_success_contract(
    monkeypatch, tmp_path
) -> None:
    expected = {"status": "started", "run_id": "route-run-1", "conductor": {"phase": "running"}}
    app, calls, state, bfm, ws_mgr = _protocol_app(monkeypatch, expected, tmp_path)

    endpoint = _registered_endpoint(
        app, "/api/protocols/{hypothesis_name}/start", "POST"
    )
    response = await endpoint(
        "demo_protocol",
        ProtocolStartPayload(operator_gated=False, auto_execute=False),
    )

    assert response == expected
    assert len(calls) == 1
    assert calls[0]["state"] is state
    assert calls[0]["bfm"] is bfm
    assert calls[0]["ws_mgr"] is ws_mgr
    assert calls[0]["hypothesis_name"] == "demo_protocol"
    assert calls[0]["payload"].operator_gated is False


@pytest.mark.asyncio
async def test_protocol_route_preserves_service_validation_failure(
    monkeypatch, tmp_path
) -> None:
    blocked = JSONResponse(
        status_code=409,
        content={"reason_code": "representative_start_block", "error": "start blocked"},
    )
    app, calls, *_ = _protocol_app(monkeypatch, blocked, tmp_path)

    endpoint = _registered_endpoint(
        app, "/api/protocols/{hypothesis_name}/start", "POST"
    )
    response = await endpoint("demo_protocol", ProtocolStartPayload())

    assert response.status_code == 409
    assert json.loads(response.body) == {
        "reason_code": "representative_start_block",
        "error": "start blocked",
    }
    assert len(calls) == 1


class _TechnicalWorkflows:
    def __init__(self):
        self.begun = []

    def list(self) -> list:
        return []

    def begin(self, profile_id: str, **kwargs) -> dict:
        self.begun.append(profile_id)
        return {"workflow_id": "workflow-1", "workflow_profile": profile_id, "status": "queued"}


def _testing_app():
    workflows = _TechnicalWorkflows()
    state = SimpleNamespace(
        testing_campaigns=SimpleNamespace(active_workflow=lambda: None),
        cyton_aux_probe=SimpleNamespace(status=lambda: {"status": "idle"}),
        technical_validation_workflows=workflows,
        eeg_device=SimpleNamespace(state=_DeviceState(active="hardware", selected="hardware")),
        vr_device=SimpleNamespace(state=_DeviceState(active="emulator", selected="emulator")),
        quest=SimpleNamespace(adb_status=lambda: {"authorized": False}),
        acquisition_purpose=SimpleNamespace(select=lambda purpose: {"purpose": purpose}),
        bfm=SimpleNamespace(),
        ws_mgr=SimpleNamespace(),
    )
    app = FastAPI()
    register_testing_routes(app, state)
    return app, workflows


@pytest.mark.parametrize(
    "profile_id",
    ["technical_validation_dry.v1", "technical_validation_phantom_reversal.v1", "no_such_profile.v1"],
)
@pytest.mark.asyncio
async def test_testing_routes_never_start_a_protocol_recording(profile_id) -> None:
    """P5: the Diagnostics technical-workflow start route used to start an
    ordinary aliasing protocol recording (``start_protocol_use_case``) for the
    dry-hardware and phantom-reversal workflows. Both are deleted; the two live
    profiles record through their own collectors, so the route has no protocol
    start path and refuses any other profile before a workflow is created."""

    assert not hasattr(routes_testing, "start_protocol_use_case")
    app, workflows = _testing_app()
    endpoint = _registered_endpoint(
        app, "/api/diagnostics/testing/technical-workflows/{profile_id}", "POST"
    )
    response = await endpoint(
        profile_id,
        routes_testing.TechnicalWorkflowStartPayload(operator_confirmed=True, input_confirmed=True),
    )

    assert isinstance(response, JSONResponse)
    assert response.status_code == 409
    body = json.loads(response.body)
    assert body["status"] == "blocked"
    assert "unknown guided technical-validation workflow" in body["error"]
    assert workflows.begun == []


def test_testing_source_has_no_protocol_route_locator_or_endpoint_call() -> None:
    source = inspect.getsource(register_testing_routes)
    assert "for route in app.routes" not in source
    assert "route.endpoint" not in source
    assert "protocol_start_endpoint" not in source


@pytest.mark.asyncio
async def test_http_start_door_never_passes_the_campaign_only_more_runs_follow_flag(
    monkeypatch, tmp_path
) -> None:
    """eeg-review (PR #418, fix-forward): ``more_runs_follow`` keeps the board
    streaming at a normal Run end on the promise that a campaign will release
    it. Only the campaign executor (which calls the service directly) may set
    it; a plain Start / the dedicated Main door (both through this route) never
    carries it, whatever a client posts."""
    expected = {"status": "started", "run_id": "route-run-2"}
    app, calls, *_ = _protocol_app(monkeypatch, expected, tmp_path)
    endpoint = _registered_endpoint(app, "/api/protocols/{hypothesis_name}/start", "POST")

    response = await endpoint("demo_protocol", ProtocolStartPayload(more_runs_follow=True))

    assert response == expected
    assert calls[0]["payload"].more_runs_follow is False
