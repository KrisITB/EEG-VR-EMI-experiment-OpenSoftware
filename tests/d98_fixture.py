"""D-98 fixture: the extraction-manifest fields a valid host-clock placement leaves."""

from __future__ import annotations


def d98_manifest_fields(latency_allowance_ms: float = 0.0, **block_updates) -> dict:
    block = {
        "policy": "d98_host_send_time_placement.v1", "basis": "host_send_times",
        "latency_allowance_ms": latency_allowance_ms, "board_rate_hz_vs_host": 250.43, "anchor_attempts_used": 194,
        "c3": {"tolerance_ms": 8.0, "c3a_failures": [], "c3a_attempts_disagree": [3], "c3b_epochs_with_pause_in_bracket": [7, 8], "no_bracket": [95]},
        "c3_live": {"tolerance_ms": 12.0, "rows_lost_or_pause_in_bracket": [7, 9], "anchor_not_last_attempt": [], "attempts_disagree": [4], "no_bracket": [95]},
        "guard_consequence": {"live_only_row_loss_epochs": [], "sd_guard_spare_negative_after_loss": [7], "live_guard_spare_negative_after_loss": [7, 9]},
        "pause_handling": "unchanged: each slice is exactly 2,500 SD / 1,250 live rows from its start",
        "pause_rule_status": "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)",
    }
    block.update(block_updates)
    return {
        "host_placement": block,
        "source_identity": {"slice_placement": {"policy": "d98_host_send_time_placement.v1", "basis": "host_send_times", "latency_allowance_ms": latency_allowance_ms}},
    }
