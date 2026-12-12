"""PR #662 [EEG] review F4: when is a post-Run scan not a contact measurement?

Not valid when the board required configuration recovery, when the scan's own
``scan_status`` says ``recovery_required``, or when channels were scanned and
the scan-end register verification is anything other than ``verified``.
A summary without these fields (synthetic/emulated scans) stays valid, and so
does a scan that sent no board commands. Pure function; no device.
"""

from __future__ import annotations

import pytest

from eeg.protocol_execution.post_scan_not_valid import post_scan_not_valid_reason

pytestmark = pytest.mark.tier1

_CHANNELS = {"CH01": {"z_kohm": 40.0}}


def test_scan_status_recovery_required_is_not_valid():
    summary = {"channels": _CHANNELS, "scan_status": "recovery_required", "recovery_required": False}
    assert post_scan_not_valid_reason(summary) is not None


@pytest.mark.parametrize("status", ["mismatch", "not_run", "unreadable", "", None])
def test_unverified_register_check_after_a_scan_is_not_valid(status):
    summary = {"channels": _CHANNELS, "register_verification": {"status": status}}
    reason = post_scan_not_valid_reason(summary)
    assert reason is not None
    assert "register verification" in reason


def test_failed_register_check_and_recovery_stay_not_valid():
    assert post_scan_not_valid_reason(
        {"channels": _CHANNELS, "register_verification": {"status": "failed", "detail": "x"}}
    )
    assert post_scan_not_valid_reason({"recovery_required": True})


def test_verified_scan_is_valid():
    summary = {
        "channels": _CHANNELS,
        "scan_status": "completed",
        "recovery_required": False,
        "register_verification": {"status": "verified"},
    }
    assert post_scan_not_valid_reason(summary) is None


def test_summary_without_the_fields_and_a_scan_without_board_commands_stay_valid():
    assert post_scan_not_valid_reason({"channels": _CHANNELS}) is None
    assert post_scan_not_valid_reason(None) is None
    assert post_scan_not_valid_reason(
        {"channels": {}, "register_verification": {"status": "not_run_no_board_commands"}}
    ) is None
