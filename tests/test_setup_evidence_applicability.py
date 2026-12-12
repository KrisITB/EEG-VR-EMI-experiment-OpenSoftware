"""D-48 (OF-15, human researcher, 2026-09-22): "Setup evidence is bound to
device identity, not to a connection. Quality-limits, timing and contact
records taken during setup remain valid while the board identity, the
headset identity, the software identity and the configuration fingerprint
are unchanged. Loss or re-establishment of a connection does not
invalidate them. No clock expiry."

Astra operator-flow checklist item 10: "reopen two days later with valid
unchanged fixtures, then with altered relevant identity; first reuses
setup evidence, second explains exactly what must be repeated. Neither
bypasses live readiness."

``eeg.eeg_preflight.evaluate_setup_evidence_applicability`` is the generic,
record-shape-agnostic identity comparator this dispatch (round-33 J6)
adds; these tests exercise it directly (no route/HTTP layer, no hardware).
"""

from __future__ import annotations

import pytest

from eeg.eeg_preflight import evaluate_setup_evidence_applicability

pytestmark = pytest.mark.tier1


def _identity(**overrides):
    base = {"board_identity": "board-001", "quest_serial": "quest-001", "commit_sha": "abc123", "runtime_fingerprint": "fp-1"}
    base.update(overrides)
    return base


def test_GREEN_unchanged_identity_and_fingerprint_stays_applicable():
    result = evaluate_setup_evidence_applicability(
        _identity(), _identity(),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result == {"applicable": True, "reason": None, "changed": []}


def test_RED_a_different_board_identity_invalidates_with_a_specific_reason():
    # 2026-11-15 (human researcher, PM 6903559737): the board identity is the
    # serial port path, compared by kind only -- another port stays applicable;
    # an emulator board in place of a connected one still invalidates.
    assert evaluate_setup_evidence_applicability(
        _identity(board_identity="/dev/ttyUSB0"), _identity(board_identity="/dev/ttyUSB1"),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )["applicable"] is True
    result = evaluate_setup_evidence_applicability(
        _identity(board_identity="board-001"), _identity(board_identity="EMULATOR"),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result["applicable"] is False
    assert result["reason"] == "no longer current — board identity changed"
    assert result["changed"] == ["board_identity"]


def test_RED_a_different_headset_identity_invalidates_with_a_specific_reason():
    result = evaluate_setup_evidence_applicability(
        _identity(quest_serial="quest-001"), _identity(quest_serial="quest-002"),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result["applicable"] is False
    assert result["reason"] == "no longer current — headset identity changed"
    assert result["changed"] == ["quest_serial"]


def test_RED_a_different_software_identity_invalidates_with_a_specific_reason():
    result = evaluate_setup_evidence_applicability(
        _identity(runtime_fingerprint="fp-1"), _identity(runtime_fingerprint="fp-2"),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result["applicable"] is False
    assert result["reason"] == "no longer current — software identity changed"
    assert result["changed"] == ["runtime_fingerprint"]


def test_RED_a_different_config_fingerprint_invalidates_with_a_specific_reason():
    result = evaluate_setup_evidence_applicability(
        _identity(), _identity(),
        recorded_config_fingerprint="fp-OLD", live_config_fingerprint="fp-NEW",
    )
    assert result["applicable"] is False
    assert result["reason"] == "no longer current — configuration fingerprint changed"
    assert result["changed"] == ["config_fingerprint"]


def test_RED_multiple_changed_identities_are_all_named():
    result = evaluate_setup_evidence_applicability(
        # 2026-11-15 (PM 6903559737): the board is compared by kind only.
        _identity(board_identity="board-001", quest_serial="quest-001"),
        _identity(board_identity="EMULATOR", quest_serial="quest-002"),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result["applicable"] is False
    assert "board identity" in result["reason"]
    assert "headset identity" in result["reason"]
    assert result["changed"] == ["board_identity", "quest_serial"]


def test_GREEN_a_missing_live_or_recorded_field_is_never_treated_as_a_mismatch():
    """A field absent from either side is 'nothing to compare', never a
    false invalidation -- mirrors
    eeg.operational_qc.qc_record.validate_qc_threshold_record's own
    ``live_identity is None`` skip-comparison convention."""

    result = evaluate_setup_evidence_applicability(
        {"board_identity": "board-001", "runtime_fingerprint": "rf-1"},  # quest_serial absent
        {"board_identity": "board-001", "quest_serial": "quest-001", "runtime_fingerprint": "rf-1"},
        recorded_config_fingerprint=None, live_config_fingerprint="fp-1",
    )
    assert result == {"applicable": True, "reason": None, "changed": []}
    # D-67: the runtime fingerprint is the one exception -- absent or unknown on
    # EITHER side never matches (fail-closed).
    for recorded, live in (({}, {"runtime_fingerprint": "rf-1"}), ({"runtime_fingerprint": "rf-1"}, {})):
        gone = evaluate_setup_evidence_applicability(
            {"board_identity": "board-001", **recorded}, {"board_identity": "board-001", **live},
            recorded_config_fingerprint=None, live_config_fingerprint="fp-1",
        )
        assert gone["applicable"] is False and gone["changed"] == ["runtime_fingerprint"]


def test_GREEN_reconnect_alone_never_appears_as_an_identity_or_a_field_here():
    """D-48: 'Loss or re-establishment of a connection does not invalidate
    them.' There is no connection-shaped field in this comparator's
    vocabulary at all (only board/headset/software identity + config
    fingerprint) -- a reconnect cannot invalidate what this function never
    looks at."""

    result = evaluate_setup_evidence_applicability(
        _identity(), _identity(),
        recorded_config_fingerprint="fp-1", live_config_fingerprint="fp-1",
    )
    assert result["applicable"] is True


def test_GREEN_no_clock_expiry_the_function_takes_no_timestamp_argument():
    """D-48: 'No clock expiry.' Asserted structurally: the function's own
    signature carries no timestamp/age/ttl parameter of any kind."""

    import inspect

    params = inspect.signature(evaluate_setup_evidence_applicability).parameters
    for name in params:
        assert "time" not in name.lower()
        assert "clock" not in name.lower()
        assert "expir" not in name.lower()
        assert "ttl" not in name.lower()
        assert "age" not in name.lower()
