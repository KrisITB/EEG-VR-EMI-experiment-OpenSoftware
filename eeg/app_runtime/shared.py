"""Shared logger, constants and generic helper for the app_runtime package.

Part of the move-only split of the former single-file ``eeg/app_runtime.py``
((a)). No logic changed:
this module carries the module logger, the default-value constants,
and the one small generic helper (``_without_binary_content``) that the
original single-file module defined at its top level, ahead of any class.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("eeg-vr-emi")
DEFAULT_POLL_INTERVAL_S = 0.03
DEFAULT_MAX_WS_CLIENTS = 10


def _without_binary_content(value):
    if isinstance(value, dict):
        return {key: _without_binary_content(item) for key, item in value.items() if key != "content"}
    if isinstance(value, list):
        return [_without_binary_content(item) for item in value]
    return value
