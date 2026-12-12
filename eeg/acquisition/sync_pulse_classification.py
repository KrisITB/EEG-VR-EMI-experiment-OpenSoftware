"""Classify every sent sync pulse.

Each pulse on the record lands in exactly one of four classes, so a pulse
that yields no anchor is never just "missing":

``matched``
    The UNCHANGED matcher (``eeg.acquisition.board_time``) credited it with
    an anchor.
``half_flagged_pair``
    A timestamp-set row arrived in the pulse's reply window but its board
    time could not be decoded (``half_flagged_pair`` / ``mixed_footer`` in
    the adapter's ``timestamp_row_log``). BrainFlow 5.22.2 stores the mean
    of the Cyton and Daisy AUX bytes in one row
    (``cyton_daisy.cpp`` lines 125-136), so a half's own board-time bytes
    are not recoverable. **No board time is ever attached to such a pulse.**
``outside_window``
    A decodable reply for this pulse's span exists but the matcher refused
    it (arrived after the window cap, ambiguous, wrong type).
``absent``
    No timestamp-set row at all in the pulse's span. Under the BrainFlow
    row construction this also covers pairs where only the *even* half was
    flagged: the row footer is the odd partner's stop byte only (expected
    C4/C6 in timestamp mode, which is board-wide; unverified on hardware),
    which is filtered out as not timestamp-set, so the flag is invisible.

Pure classification: no verification rule, threshold or fit lives here.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from eeg.acquisition.board_time import (
    SyncAnchorStatus, _run_sync_pulse_matcher, screen_halved_pulse_anchors,
)

CLASS_MATCHED = "matched"
CLASS_HALF_FLAGGED_PAIR = "half_flagged_pair"
CLASS_OUTSIDE_WINDOW = "outside_window"
CLASS_ABSENT = "absent"
#: a decoded pulse excluded from the clock fit because its value is
#: half of a value on the line (``board_time.screen_halved_pulse_anchors``).
#: Like ``half_flagged_pair`` it is undecoded/excluded, never matched. Its
#: count key appears in ``counts`` only when at least one such pulse exists,
#: so every earlier record keeps its exact shape.
CLASS_HALF_VALUE_PULSE = "half_value_pulse"
CLASSES = (CLASS_MATCHED, CLASS_HALF_FLAGGED_PAIR, CLASS_OUTSIDE_WINDOW, CLASS_ABSENT)

#: Row-log statuses whose board time could not be decoded.
_UNDECODED_STATUSES = frozenset({"half_flagged_pair", "mixed_footer"})
#: Same bound as the driver's own per-pulse polling deadline.
_SPAN_CAP_S = 1.0


def _send(command: Mapping[str, Any]) -> float:
    return float(command.get("host_send_monotonic_time", command.get("host_send_time_s")))


def _recv(packet: Mapping[str, Any]) -> float:
    return float(packet.get("host_receive_monotonic_time", packet.get("host_receive_time_s")))


def classify_sync_pulses(
    block: Mapping[str, Any],
    row_log: Sequence[Mapping[str, Any]] | None,
    row_log_truncated: int = 0,
) -> dict[str, Any]:
    """Classify every command in one ``{"commands", "packets"}`` scale block."""

    commands = list(block.get("commands") or [])
    packets = list(block.get("packets") or [])
    log = list(row_log or [])
    matched_ids: set[str] = set()
    round_trip_ms: dict[str, float] = {}
    half_value_ids: set[str] = set()
    if commands:
        matcher = _run_sync_pulse_matcher(commands, packets)
        for item in matcher.evidence:
            if item.status is SyncAnchorStatus.MATCHED and item.sync_command_id is not None:
                matched_ids.add(str(item.sync_command_id))
                # each matched pulse's round-trip time is recorded.
                round_trip_ms[str(item.sync_command_id)] = (
                    float(item.host_receive_monotonic_time)
                    - float(item.host_send_monotonic_time)
                ) * 1000.0
        # the same single screening helper the fit/verdict use
        for excluded_pulse in screen_halved_pulse_anchors(matcher.fit_anchors()).excluded:
            half_value_ids.add(str(excluded_pulse.sync_command_id))
            matched_ids.discard(str(excluded_pulse.sync_command_id))

    per_pulse: list[dict[str, Any]] = []
    counts = {name: 0 for name in CLASSES}
    for index, command in enumerate(commands):
        identity = str(command.get("sync_command_id") or command.get("command_identity"))
        start = _send(command)
        end = start + _SPAN_CAP_S
        if index + 1 < len(commands):
            end = min(end, _send(commands[index + 1]))
        undecoded = [
            row for row in log
            if row.get("status") in _UNDECODED_STATUSES
            and start <= float(row.get("receive_monotonic", float("-inf"))) < end
        ]
        decodable_packets = [p for p in packets if start <= _recv(p) < end]
        if identity in half_value_ids:
            cls = CLASS_HALF_VALUE_PULSE
            reason = "half_value_pulse: decoded value is half of a value on the clock line; excluded from the fit, not matched"
        elif identity in matched_ids:
            cls, reason = CLASS_MATCHED, "anchor credited by the sync-pulse matcher"
        elif undecoded:
            cls = CLASS_HALF_FLAGGED_PAIR
            reason = "timestamp-set row in window but board time not decodable (averaged pair); none credited"
        elif decodable_packets:
            cls = CLASS_OUTSIDE_WINDOW
            reason = "decodable reply exists but the matcher refused it (outside its window, ambiguous or wrong type)"
        else:
            cls, reason = CLASS_ABSENT, "no timestamp-set row in the pulse's span (includes even-flagged pairs, whose flag is invisible in the row footer)"
        counts[cls] = counts.get(cls, 0) + 1
        entry = {
            "command_identity": identity,
            "class": cls,
            "reason": reason,
            "undecoded_row_count": len(undecoded),
        }
        if identity in round_trip_ms:
            entry["round_trip_ms"] = round_trip_ms[identity]
        per_pulse.append(entry)
    truncated = int(row_log_truncated or 0)
    return {
        "sent": len(commands),
        "counts": counts,
        "per_pulse": per_pulse,
        "row_log_truncated": truncated,
        "classification_complete": truncated == 0,
    }


__all__ = [
    "CLASSES",
    "CLASS_ABSENT",
    "CLASS_HALF_FLAGGED_PAIR",
    "CLASS_HALF_VALUE_PULSE",
    "CLASS_MATCHED",
    "CLASS_OUTSIDE_WINDOW",
    "classify_sync_pulses",
]
