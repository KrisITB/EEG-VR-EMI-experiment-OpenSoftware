"""Shared fixture for the D-60 single ping-group tests: a synthetic
``sync.clock_check`` block with a chosen number of pings and a chosen
fitted drift (ppm, the sign and unit
``fit_host_board_affine`` reports). Not a test module."""

from __future__ import annotations


def clock_check_block(
    n: int = 60,
    *,
    drift_ppm: float = 0.0,
    spacing_s: float = 2.0,
    matched: int | None = None,
    jitter_s: float = 0.0004,
) -> dict:
    """``n`` pings ``spacing_s`` apart; the board time is scaled so the
    fit reports ``drift_ppm`` (to well under 1 ppm). Only the first ``matched`` pings
    (default all) get a reply packet; the rest are honest misses."""

    matched = n if matched is None else matched
    commands, packets = [], []
    for i in range(n):
        t = i * spacing_s
        commands.append({
            "command_identity": f"clock_check:sync:{i}",
            "sync_command_id": f"clock_check:sync:{i}",
            "semantic_event_identity": "operational_qc_clock_check",
            "host_send_time_s": 100.0 + t,
            "host_send_monotonic_time": 100.0 + t,
            "expected_packet_type": "C5",
        })
        if i < matched:
            recv = 100.0 + t + 0.010 + (jitter_s if i % 2 else -jitter_s)
            packets.append({
                "packet_ordinal": i,
                "packet_identity": f"clock_check:packet:{i}",
                "board_time_ms": t * 1000.0 / (1.0 + drift_ppm * 1e-6),
                "host_receive_time_s": recv,
                "host_receive_monotonic_time": recv,
                "packet_type": "timestamp_set_accel",
            })
    return {"commands": commands, "packets": packets}
