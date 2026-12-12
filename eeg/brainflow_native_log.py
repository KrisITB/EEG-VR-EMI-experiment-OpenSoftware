"""Send BrainFlow's native C++ board logger to a file instead of the console.

BrainFlow's native logger (``[board_logger]`` lines) writes to stderr by default,
and ``eeg.board`` enables its TRACE level, which floods the operator terminal
(~25,000 lines per 4 hours).  ``BoardShim.set_log_file`` redirects it inside the
library: no stdout/stderr pipe, no reader thread, nothing that can stall the
server.  BrainFlow 5.22.2 opens the file in append mode, so earlier content
(session evidence) is never truncated; there is deliberately no rate limiter.

Fail-safe: any problem leaves BrainFlow's defaults and logs a Python warning.
Set ``EEG_BRAINFLOW_NATIVE_LOG=0`` to disable.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger("eeg-vr-emi")

LOG_FILE_NAME = "brainflow_native.log"
_DISABLE_VALUES = {"0", "false", "off", "no"}


def _board_shim():
    from brainflow.board_shim import BoardShim

    return BoardShim


def configure_brainflow_native_log(log_dir) -> Path | None:
    """Redirect BrainFlow's native log to ``<log_dir>/brainflow_native.log``.

    Returns the file path, or ``None`` when disabled or on failure.  Never raises.
    """
    if os.getenv("EEG_BRAINFLOW_NATIVE_LOG", "1").strip().lower() in _DISABLE_VALUES:
        return None
    try:
        path = Path(log_dir) / LOG_FILE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        _board_shim().set_log_file(str(path))
        logger.info("BrainFlow native log redirected to %s", path)
        return path
    except Exception as exc:  # noqa: BLE001 - fail-safe by design
        logger.warning("Could not redirect BrainFlow native log (defaults kept): %s", exc)
        return None
