"""T-125: the Campaign page's Refresh H1 contrast reads the frozen collision-safe
control registry through one read-only route (display only).

The browser cannot import Python, so ``GET /api/run-page/refresh-h1-controls``
serves the H1 rows of ``eeg.analysis.components.build_component_registry()``.
These tests check that what is served equals the registry itself; there is no
copied table anywhere, in the route or here."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.analysis.components import PATHS, alias_coordinate_hz, build_component_registry
from eeg.routes_run_page import refresh_h1_display_controls, register_run_page_routes

pytestmark = [pytest.mark.tier1]


def _h1_rows():
    return [row for row in build_component_registry()["components"] if row["harmonic"] == 1]


def test_served_controls_equal_the_registry_for_every_condition():
    served = refresh_h1_display_controls()
    registry = build_component_registry()
    assert served["registry_id"] == registry["registry_id"]
    assert served["registry_digest"] == registry["registry_digest"]
    assert served["harmonic"] == 1
    assert served["display_only"] is True
    assert served["wireless_sample_rate_hz"] == PATHS["wireless"]
    rows = _h1_rows()
    assert [item["condition_hz"] for item in served["conditions"]] == [row["active_condition_hz"] for row in rows]
    for item, row in zip(served["conditions"], rows):
        assert item["final_control_conditions_hz"] == row["final_control_conditions_hz"]
        assert item["wireless_alias_hz"] == row["aliases_hz"]["wireless"]
        # F (pm256): the fundamental at the declared display rate (board clock), not the label.
        assert item["wireless_alias_hz"] == alias_coordinate_hz(row["physical_frequency_hz"], PATHS["wireless"])
        assert item["condition_hz"] not in item["final_control_conditions_hz"]


def test_route_serves_the_same_payload_read_only():
    app = FastAPI()
    register_run_page_routes(app, SimpleNamespace(), None)
    client = TestClient(app)
    response = client.get("/api/run-page/refresh-h1-controls")
    assert response.status_code == 200
    assert response.json() == refresh_h1_display_controls()
    assert client.post("/api/run-page/refresh-h1-controls").status_code == 405
