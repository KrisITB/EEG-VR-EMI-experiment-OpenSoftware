"""F4 ([EEG] review of Design Y, PR #677) and the removal of the hidden route (PM pm165, issue #588; ledger T-329).

History: the direct route ``POST /api/experiments/experiment1.v1/main-run/start`` started a real Main Run for any
HTTP client although no operator page called it, and F4 made it apply the pair interruption rule (preregistration
v1.0, "A Run interrupted during a sitting": any interruption from the end of the first Run to the end of the second
Run of a pair re-runs the whole pair). The researcher decided to remove the route ("Yes; remove the hidden route"),
so Main is started only by the collection controller (``/collection-controller/start`` and ``/continue``, through
``start_provisional_main_slot``), which applies the pair rule at every start and resume.

What this file now pins:

* the route table is the contract: the route is absent, a POST gets 404 or 405, and nothing in ``static/`` or
  ``eeg/`` refers to it;
* the pair rule through the surviving path (the controller), in the two F4 situations: a refused second Run is
  recorded again as a pair, and a pair is never recorded again once the statistical analysis has started (fail
  closed, the second Run is never started alone). The broader rule tests are ``tests/test_d117_pair_restart_main.py``.

No hardware.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

import eeg.routes_protocols as routes_protocols
from tests.test_d117_pair_restart_main import (
    _pair2,
    _pause_then_continue,
    _slots,
    _world,
)

REMOVED_ROUTE = "/api/experiments/experiment1.v1/main-run/start"
REMOVED_MARKER = "main-run" + "/start"  # built in two parts so this file does not itself match the search
REPO = Path(__file__).resolve().parents[1]
SURVIVING_STARTS = (
    "/api/experiments/experiment1.v1/collection-controller/start",
    "/api/experiments/experiment1.v1/collection-controller/continue",
)


def _app() -> FastAPI:
    state = SimpleNamespace(
        experiment1_study_state=object(),
        frozen_allocation=object(),
        attempt_registry=SimpleNamespace(data_root=Path("unused")),
        investigator_validation=object(),
        protocol_conductor=SimpleNamespace(is_running=lambda: False),
        operator_gate=SimpleNamespace(clear=lambda: None),
    )
    app = FastAPI()
    routes_protocols.register_protocol_routes(app, state, SimpleNamespace(_impedance_running=False), SimpleNamespace())
    return app


def test_the_direct_main_start_route_is_absent_from_the_route_table():
    app = _app()
    paths = {getattr(route, "path", "") for route in app.routes}
    assert REMOVED_ROUTE not in paths
    assert not any(path.endswith("/main-run/start") for path in paths)
    # the controller doors that start Main stay.
    for door in SURVIVING_STARTS:
        assert door in paths


def test_a_post_to_the_removed_route_is_404_or_405_and_starts_nothing():
    response = TestClient(_app()).post(REMOVED_ROUTE, json={"operator_label": "investigator"})
    assert response.status_code in {404, 405}, response.text


def test_the_read_only_main_run_status_route_stays():
    paths = {getattr(route, "path", "") for route in _app().routes}
    assert "/api/experiments/experiment1.v1/main-run" in paths


def test_nothing_in_static_or_eeg_calls_the_removed_route():
    callers = []
    for top in ("static", "eeg"):
        for path in sorted((REPO / top).rglob("*")):
            if path.is_file() and path.suffix in {".py", ".js", ".mjs", ".html"}:
                if REMOVED_MARKER in path.read_text(encoding="utf-8", errors="replace"):
                    callers.append(str(path.relative_to(REPO)))
    assert callers == []


def test_the_direct_start_helpers_are_gone():
    source = (REPO / "eeg" / "routes_protocols.py").read_text(encoding="utf-8")
    for name in ("direct_main_start_busy_block", "direct_main_start_pair_rule", "direct_pair_rule_refusals"):
        assert name not in source


# --- the pair rule through the surviving path (the controller) -------------------------------------------------


def test_a_refused_second_run_is_recorded_again_as_a_pair_by_the_controller(tmp_path):
    """The F4 situation (Run 1 recorded, the Run 2 start refused): the controller never records Run 2 alone."""

    w = _world(tmp_path)
    w.executor.refuse[4] = 1
    mid, _final = _pause_then_continue(w)
    assert mid["state"] == "paused_by_gate" and mid["recorded"] == [1, 2, 3]
    assert _slots(w)[:7] == [1, 2, 3, 3, 4, 5, 6], _slots(w)
    assert _pair2(w)["1"]["state"] == "superseded"


def test_the_controller_fails_closed_once_the_analysis_has_started(tmp_path):
    w = _world(tmp_path)
    w.executor.interrupt[4] = 1

    async def go():
        await w.controller.start(mode="full_auto", operator_identity="op")
        await w.controller.wait()
        w.guard.mark_started("analysis-1")
        return await w.controller.continue_full_auto(operator_identity="op")

    status = asyncio.run(go())
    assert status["state"] == "paused_by_gate"
    assert status["pause_reason_code"] == "pair_restart_refused_analysis_started"
    assert _slots(w) == [1, 2, 3]  # Run 4 was never recorded alone
    assert ("1" not in _pair2(w)) or (_pair2(w)["1"]["state"] != "superseded")
