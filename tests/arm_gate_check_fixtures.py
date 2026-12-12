"""Shared helpers for the phase-4 run-check module tests (redesign B): the
checks that wrap an Arm gate function of ``eeg/routes_arm.py``.

The state and board doubles are the ones the Arm route suite already uses
(``tests/test_routes_arm.py``); a context is built by the real controller, so
every module sees the board only through ``QueryOnlyBoard`` and the
read-only ``ReadOnlyBoardManager``.
"""

from __future__ import annotations

import json

from eeg.run_checks.contract import ALL_PURPOSES, Scope
from eeg.run_checks.controller import RunStartController
from tests.test_routes_arm import (  # noqa: F401  (re-exported for the module tests)
    _all_passing_readiness_checks,
    _BoardManager,
    _State,
)


def arm_through_steps(monkeypatch, ra, state, bfm, **kwargs):
    """Run the real ``attempt_arm`` with the readiness doubles of the Arm
    route suite and a valid study configuration, so it reaches its steps."""

    from eeg import study_config

    monkeypatch.setattr(ra, "build_readiness_checks", lambda state, bfm: _all_passing_readiness_checks())
    monkeypatch.setattr(study_config, "fingerprint", lambda: "cfg-fp")
    return ra.attempt_arm(state, bfm, **kwargs)


def context(state, bfm, *, purpose: str = "TECHNICAL_VALIDATION", enforce: bool = True):
    return RunStartController([]).build_context(
        state=state, bfm=bfm, purpose=purpose, occasion=Scope.EVERY_RUN, run_index=2,
        campaign_id="campaign-fixture", enforce_prerun_signature=enforce,
    )


def assert_declaration(module, *, name, needs_stream, on_fail, scope=Scope.ALWAYS, purposes=ALL_PURPOSES):
    check = module.CHECK
    assert check.name == name == module.NAME
    assert check.purposes == purposes
    assert check.scope == scope
    assert check.needs_stream is needs_stream
    assert check.on_fail is on_fail


def assert_same_gate(result, expected: dict, *, reason_code: str) -> None:
    """The module's result, as a gate mapping, is the Arm function's own
    mapping (same keys, order and texts); a failure carries ``reason_code``."""

    actual = result.to_gate_mapping()
    assert list(actual) == list(expected)
    assert json.dumps(actual, default=str) == json.dumps(expected, default=str)
    assert result.reason_code == ("passed" if expected["passed"] else reason_code)
