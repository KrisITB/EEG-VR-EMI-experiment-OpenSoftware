"""Whole-head and direct Run-cell aggregation rules."""

from __future__ import annotations

import math
import numpy as np


def whole_head_db(channel_bandpowers_uv2: np.ndarray) -> float:
    values = np.asarray(channel_bandpowers_uv2, dtype="<f8")
    if values.shape != (16,) or not np.isfinite(values).all() or np.any(values <= 0):
        raise ValueError("Primary whole-head response requires all 16 finite positive channel powers")
    power = float(np.mean(values))
    return float(10.0 * math.log10(power / 1.0))
