"""Shared Experiment 1 amplifier-rail detection contract."""

from __future__ import annotations

import math
from typing import Iterable


RAIL_DETECTION_POLICY_ID = "experiment1_rail_detection.v1"
RAILED_UV_THRESHOLD = 187000.0


def rail_channel_mask(values: Iterable[object]) -> int:
    """Return the zero-based channel bit mask using the frozen strict-> rule."""

    mask = 0
    for channel_index, value in enumerate(values):
        numeric = float(value)
        if math.isfinite(numeric) and abs(numeric) > RAILED_UV_THRESHOLD:
            mask |= 1 << channel_index
    return mask


def rail_channels_from_mask(mask: int, *, channel_count: int = 16) -> list[int]:
    """Project a rail bit mask to sorted one-based channel numbers."""

    value = int(mask)
    return [index + 1 for index in range(int(channel_count)) if value & (1 << index)]


def rail_channel_labels(mask: int, *, channel_count: int = 16) -> list[str]:
    """Project a rail bit mask to stable human channel labels."""

    return [f"CH{channel}" for channel in rail_channels_from_mask(mask, channel_count=channel_count)]


__all__ = [
    "RAIL_DETECTION_POLICY_ID",
    "RAILED_UV_THRESHOLD",
    "rail_channel_labels",
    "rail_channel_mask",
    "rail_channels_from_mask",
]
