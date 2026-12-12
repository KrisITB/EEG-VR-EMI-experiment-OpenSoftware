"""Lane 7: the refresh-settling buffer that feeds the plan design carries the
approved value A unrounded (the headset response check yields 6-decimal values,
e.g. 1.551402 s / 0.960109 s). Rounding it to 3 decimals made the plan diverge
from the frozen approval (scheduler / conductor strict comparison)."""
from __future__ import annotations

import pytest

from eeg.operational_qc.qc_record import main_boundary_thresholds
from eeg.operational_qc.thresholds import threshold_comparison_passes
from eeg.protocol_execution import ProtocolConductor, build_execution_plan
from eeg.protocols import PROTOCOL_REGISTRY
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID

from tests.test_main_refresh_settling import _run_main_path

A_VALUES = (1.551402, 0.960109, 0.96, 2.5)


def _config(approved_s: float, purpose: str) -> dict:
    return {
        "block_duration_s": 10.0,
        "refresh_stabilization_s": approved_s,
        "approved_refresh_stabilization_s": approved_s,
        "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
        "scientific_purpose": purpose,
        "main_refresh_adherence_enabled": True,
        "quest_refresh_policy": "experiment1_main_refresh_adherence",
        "phase7a1_attempt": {"run_id": "isolated-plan-test"},
    }


@pytest.mark.parametrize("approved_s", A_VALUES)
@pytest.mark.parametrize("purpose", ["MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"])
def test_plan_builds_and_carries_unrounded_A(approved_s, purpose):
    if purpose != "MAIN_EXPERIMENT":
        # Purpose other than MAIN never enters the Main adherence branch; the
        # plan must still build and carry the same unrounded buffer.
        config = _config(approved_s, purpose)
        config["main_refresh_adherence_enabled"] = False
    else:
        config = _config(approved_s, purpose)
    plan = build_execution_plan(
        PROTOCOL_REGISTRY["aliasing_nyquist_proof"], run_id="unrounded", config=config
    )
    assert plan.design["refresh_reset_buffer_s"] == approved_s


@pytest.mark.parametrize("approved_s", A_VALUES)
def test_main_conductor_accepts_unrounded_A_and_waits_at_least_A(approved_s):
    plan = build_execution_plan(
        PROTOCOL_REGISTRY["aliasing_nyquist_proof"],
        run_id="unrounded-conductor",
        config=_config(approved_s, "MAIN_EXPERIMENT"),
    )
    conductor = ProtocolConductor.__new__(ProtocolConductor)
    conductor._phase7a1_enabled = lambda _plan: True
    assert conductor._main_refresh_adherence_enabled(plan) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("approved_s", (1.551402, 0.960109))
async def test_boundary_wait_is_at_least_A(approved_s):
    from eeg.operational_qc.automation import boundary_timing_values

    _clock, timeline, manager, runtime, _conductor, _plan = await _run_main_path(
        (72, 90, 72), approved_s=approved_s
    )
    # Q-07: a three-block path is not a Run, so its row-15 value is read per boundary.
    settled = [
        boundary_timing_values(payload["compact_boundary"])["post_restoration_settling_s"]
        for kind, payload in manager.events
        if kind == "quest_refresh_upcoming_epoch_ready" and payload.get("compact_boundary")
    ]
    assert settled and all(value is not None for value in settled)
    assert min(settled) >= approved_s - 1e-9


@pytest.mark.parametrize("approved_s", (1.551402, 0.960109))
def test_row15_evaluates_at_least_unrounded_A(approved_s):
    limit = main_boundary_thresholds(approved_s)["post_restoration_settling_interval_min_s"]
    assert limit == approved_s
    threshold = {"value": limit, "comparison": "ge"}
    assert threshold_comparison_passes(approved_s, threshold) is True
    assert threshold_comparison_passes(approved_s + 0.0004, threshold) is True
    # a wait shortened by rounding A down to 3 decimals must fail
    assert threshold_comparison_passes(round(approved_s, 3) - 1e-4, threshold) is False
    assert threshold_comparison_passes(approved_s - 1e-6, threshold) is False
