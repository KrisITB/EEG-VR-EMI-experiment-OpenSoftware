"""Seed a signed D-50 ``refresh_settling`` approval line (and the live D-50
projection that re-validates it) on an ``InvestigatorValidationService``.

The D-43 fixed-window writers were deleted (Pre-run clean-up fix-forward,
2026-10-10); the only way a settling approval exists now is the D-50 line the
Protocol-signing flow writes, so tests that need "a current settling approval"
seed exactly that shape.
"""

from __future__ import annotations

RECORD_ID = "2026-10-10T01:00:00+00:00"
DIGEST = "sha256:" + "2" * 64


def d50_rule(value_s: float = 2.3, *, record_id: str = RECORD_ID, digest: str = DIGEST, blocked: bool = False) -> dict:
    return {
        "source": "headset_response_check", "decision": "D-50", "value_s": value_s,
        "record_id": record_id, "digest": digest, "blocked": blocked,
    }


def seed_signed_d50_line(service, *, value_s: float = 2.3, purpose: str = "main", **line_overrides) -> dict:
    """Write one current D-50 ``refresh_settling`` line and point the service's
    live projection at the matching D-50 rule."""
    service.protocol_snapshot_provider = lambda: {"content": {"fixed_settling_rule": d50_rule(value_s)}}
    return service._approve(
        "refresh_settling",
        {
            "source": "headset_response_check", "decision": "D-50", "purpose": purpose,
            "candidate_value_s": value_s, "approved_value_s": value_s,
            "record_id": RECORD_ID, "candidate_digest": DIGEST,
            **line_overrides,
        },
        rationale="test fixture",
    )


def signed_settling_line(value_s: float = 2.3) -> dict:
    """The record shape Arm step 6 receives from the signed D-50 reader
    (``eeg.routes_arm._signed_settling_approval``): a ``headset_response_check``
    line pinned to its record id and digest."""
    return {
        "source": "headset_response_check", "decision": "D-50", "purpose": "main",
        "candidate_value_s": value_s, "approved_value_s": value_s,
        "record_id": RECORD_ID, "candidate_digest": DIGEST, "approval_id": "TEST-D50-LINE",
    }


def patch_signed_settling(monkeypatch, value_s: float = 2.3) -> dict:
    """Make Arm step 6 see a current signed D-50 line for EVERY source and
    purpose (hardware and emulator take the same path, D-61). Use in a test
    that drives a real ``/api/arm``/``attempt_arm`` to Armed on a state double
    that has no ``InvestigatorValidationService`` wired."""
    line = signed_settling_line(value_s)
    monkeypatch.setattr("eeg.routes_arm._signed_settling_approval", lambda state, purpose: dict(line))
    return line


def supply_ms_exact_tv_settling(monkeypatch, state, value_s: float = 2.5) -> None:
    """Walk fixtures only: make the TV start see a millisecond-exact settling.

    The emulator walks do sign a real headset response check and a real
    ``hardware_system_test_only`` D-50 line, but the value they derive has sub-millisecond
    digits (e.g. 0.960109), which the shared Main plan check refuses
    (``scheduler.py`` "Main refresh-settling plan diverges from frozen approval"; open
    question for the PM, see the lane-4 report). Until that is ruled, these walks read a
    millisecond-exact value at the reader. The real-record path is tested directly in
    ``tests/test_tv_main_refresh_procedure.py`` with a real service and a real-rig record."""
    monkeypatch.setattr(
        state.investigator_validation,
        "approved_hardware_system_test_refresh_settling_duration",
        lambda *args, **kwargs: value_s,
    )
