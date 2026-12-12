"""#454 F4 / D-75(b): a D-74 radio-link recovery reaches the Run's durable
record as a compact ``radio_link_recoveries`` summary, not only nested inside
the ``physical_main_sd_close`` event."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.protocols.run_manager import ProtocolRunManager


def _recovery(outcome: str = "recovered", *, context: str = "physical_main_close_before_sd_close",
              detected_at: str = "2026-10-25T10:00:00+00:00") -> dict:
    """Shape of ``BrainFlowManager.recover_radio_link``'s record (eeg/board.py)."""

    return {
        "kind": "radio_link_recovery",
        "context": context,
        "detected_at": detected_at,
        "detection": {"command": "//", "probe_attempts": 3, "reply_bytes": 0},
        "bursts": [{"number": 1, "overflow_text_seen": True, "banner_seen": True}],
        "overflow_text": "Failure: Board RFduino buffer overflowed.",
        "banner": "OpenBCI V3 8-16 channel ... Firmware: v3.1.2 $$$",
        "configuration": {"status": "acknowledged"},
        "board_mode": {"needed": "default", "set_response": None, "verified": "default"},
        "register_check": {"status": "matches_expected"},
        "outcome": outcome,
        "failure_code": None if outcome == "recovered" else "link_not_restored",
        "failure_reason": None,
        "operator_message": "recording continues",
        "completed_at": "2026-10-25T10:00:07+00:00",
    }


def _manager(tmp_path: Path) -> tuple[ProtocolRunManager, Path]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manager = ProtocolRunManager(base_dir=tmp_path)
    manager._manifest = {"run_dir": str(run_dir), "events": [], "sd_card": {"status": "recording"}}
    return manager, run_dir


@pytest.mark.tier1
def test_sd_close_event_recovery_is_summarised_in_the_durable_record(tmp_path: Path):
    manager, run_dir = _manager(tmp_path)
    manager.record_manifest_event(
        "physical_main_sd_close",
        {
            "status": "awaiting_sd",
            "physical_close": {"sd_close_confirmed": True, "radio_link_recovery": _recovery()},
        },
    )
    saved = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))
    summary = saved["radio_link_recoveries"]
    assert summary["schema_version"] == "run_radio_link_recoveries.v1"
    assert summary["count"] == 1
    assert summary["contexts"] == ["physical_main_close_before_sd_close"]
    assert summary["outcome"] == "recovered"
    assert summary["recoveries"] == [{
        "context": "physical_main_close_before_sd_close",
        "outcome": "recovered",
        "detected_at": "2026-10-25T10:00:00+00:00",
        "completed_at": "2026-10-25T10:00:07+00:00",
        "burst_count": 1,
        "failure_code": None,
    }]
    # The full record is still kept in the event, unchanged.
    assert saved["events"][0]["payload"]["physical_close"]["radio_link_recovery"]["bursts"]


@pytest.mark.tier1
def test_failed_recovery_on_close_error_is_summarised_and_duplicates_are_not_counted(tmp_path: Path):
    manager, run_dir = _manager(tmp_path)
    failed = _recovery("failed", detected_at="2026-10-25T11:00:00+00:00")
    manager.record_manifest_event(
        "physical_main_sd_close",
        {"status": "error", "physical_close": {"radio_link_recovery": failed}},
    )
    # The same record seen again in a later event is one recovery, not two.
    manager.record_manifest_event("physical_main_sd_close_failed_on_abort", {"evidence": failed})
    summary = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))[
        "radio_link_recoveries"
    ]
    assert summary["count"] == 1
    assert summary["outcome"] == "failed"
    assert summary["recoveries"][0]["failure_code"] == "link_not_restored"


@pytest.mark.tier1
def test_events_without_a_recovery_leave_no_summary(tmp_path: Path):
    manager, run_dir = _manager(tmp_path)
    manager.record_manifest_event("physical_main_sd_close", {"status": "awaiting_sd"})
    saved = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))
    assert "radio_link_recoveries" not in saved
